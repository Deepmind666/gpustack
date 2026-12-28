from pathlib import Path

from alembic import command
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory
import sqlalchemy as sa

REVISION = "c1a84e3b752d"
TABLE = "gpu_instance_idle_records"


def test_idle_upgrade_single_downgrade_and_reupgrade(tmp_path):
    config = Config()
    config.set_main_option(
        "script_location",
        str(Path(__file__).resolve().parents[2] / "gpustack/migrations"),
    )
    url = f"sqlite:///{tmp_path / 'idle.db'}"
    config.set_main_option("sqlalchemy.url", url)
    script = ScriptDirectory.from_config(config).get_revision(REVISION)
    engine = sa.create_engine(url)
    try:
        with engine.begin() as conn:
            conn.exec_driver_sql(
                "CREATE TABLE gpu_instance_persistent_volumes ("
                "id INTEGER PRIMARY KEY, owner_principal_id INTEGER NOT NULL)"
            )
            conn.exec_driver_sql("CREATE TABLE gpu_instances (id INTEGER PRIMARY KEY)")
            conn.exec_driver_sql("INSERT INTO gpu_instances VALUES (1), (2)")
        command.stamp(config, "b6e37a509d24")
        command.upgrade(config, script.down_revision)
        query = "SELECT * FROM gpu_instances WHERE id=2"
        with engine.connect() as conn:
            parent = conn.exec_driver_sql(query).one()
        command.upgrade(config, REVISION)
        with engine.begin() as conn:
            conn.exec_driver_sql("PRAGMA foreign_keys = ON")
            assert MigrationContext.configure(conn).get_current_revision() == REVISION
            insert = "INSERT INTO gpu_instance_idle_records VALUES (?, '{}')"
            conn.exec_driver_sql(insert, (1,))
            with Operations.context(MigrationContext.configure(conn)):
                script.module.upgrade()
            rows = "SELECT * FROM gpu_instance_idle_records"
            assert conn.exec_driver_sql(rows).all() == [(1, "{}")]
            conn.exec_driver_sql("DELETE FROM gpu_instances WHERE id=1")
            assert not conn.exec_driver_sql(rows).all()
            conn.exec_driver_sql(insert, (2,))
        command.downgrade(config, "-1")
        with engine.begin() as conn:
            migration = MigrationContext.configure(conn)
            assert migration.get_current_revision() == script.down_revision
            assert not sa.inspect(conn).has_table(TABLE)
            assert conn.exec_driver_sql(query).one() == parent
            with Operations.context(migration):
                script.module.downgrade()
        command.upgrade(config, REVISION)
        with engine.connect() as conn:
            assert not conn.exec_driver_sql(rows).all()
    finally:
        engine.dispose()
