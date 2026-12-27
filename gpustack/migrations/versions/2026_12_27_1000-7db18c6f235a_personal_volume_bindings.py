"""Record personal volume choices without adopting any existing volumes.

Databases already stamped at b6e37a509d24 need a separate upgrade step.
"""

from alembic import op
import sqlalchemy as sa

from gpustack.migrations.utils import index_exists, table_exists

revision = '7db18c6f235a'
down_revision = 'b6e37a509d24'
branch_labels = None
depends_on = None

_BINDINGS = 'personal_volume_bindings'
_VOLUMES = 'gpu_instance_persistent_volumes'
_INDEX = 'uq_gpu_volume_id_owner'


def _has_index() -> bool:
    bind = op.get_bind()
    if bind.dialect.name == 'mysql':
        # OceanBase index options can defeat SQLAlchemy reflection.
        return bind.execute(sa.text(
            "SELECT 1 FROM information_schema.STATISTICS WHERE TABLE_SCHEMA = DATABASE() "
            "AND TABLE_NAME = :table AND INDEX_NAME = :name"
        ), {"table": _VOLUMES, "name": _INDEX}).first() is not None
    return index_exists(_VOLUMES, _INDEX)


def upgrade() -> None:
    # The composite FK must match a unique key on the referenced columns.
    if not _has_index():
        op.create_index(_INDEX, _VOLUMES, ['id', 'owner_principal_id'], unique=True)
    if not table_exists(_BINDINGS):
        op.create_table(
            _BINDINGS,
            sa.Column('owner_principal_id', sa.Integer(), primary_key=True),
            sa.ForeignKeyConstraint(['owner_principal_id'], ['principals.id'], ondelete='CASCADE'),
            sa.Column('cluster_id', sa.Integer(), primary_key=True),
            sa.ForeignKeyConstraint(['cluster_id'], ['clusters.id'], ondelete='CASCADE'),
            sa.Column('persistent_volume_id', sa.Integer(), nullable=True, unique=True),
            sa.ForeignKeyConstraint(
                ['persistent_volume_id', 'owner_principal_id'],
                [f'{_VOLUMES}.id', f'{_VOLUMES}.owner_principal_id'],
                ondelete='CASCADE',
            ),
        )


def downgrade() -> None:
    if table_exists(_BINDINGS):
        op.drop_table(_BINDINGS)
    if _has_index():
        op.drop_index(_INDEX, table_name=_VOLUMES)
