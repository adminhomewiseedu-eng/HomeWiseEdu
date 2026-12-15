"""Real Alembic operations in a subprocess, isolated from legacy op mocks."""
import subprocess
import sys
from pathlib import Path


def test_real_0015_upgrade_downgrade_preservation():
    subprocess.run([sys.executable, str(Path(__file__).resolve()), '--verify'], check=True, timeout=30)


def verify():
    import importlib
    import sqlalchemy as sa
    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    migration = importlib.import_module('backend.migrations.versions.0015_learning_schedule')
    engine = sa.create_engine('sqlite://')
    with engine.begin() as conn:
        for sql in ('CREATE TABLE children (id INTEGER PRIMARY KEY, name TEXT)', 'CREATE TABLE subjects (id INTEGER PRIMARY KEY)',
                    'CREATE TABLE lessons (id INTEGER PRIMARY KEY)',
                    'CREATE TABLE lesson_sessions (id INTEGER PRIMARY KEY, pedagogical_state JSON)',
                    "INSERT INTO children VALUES (1, 'A')", 'INSERT INTO subjects VALUES (1)', 'INSERT INTO lessons VALUES (1)',
                    "INSERT INTO lesson_sessions VALUES (1, '{\"current_phase\": \"TEACHING\"}')"):
            conn.exec_driver_sql(sql)
        migration.op = Operations(MigrationContext.configure(conn))
        migration.upgrade()
        assert conn.exec_driver_sql('SELECT name, lesson_minutes, start_week FROM children').one() == ('A', 30, None)
        assert conn.exec_driver_sql('SELECT active_seconds FROM lesson_sessions').scalar() == 0
        assert 'TEACHING' in conn.exec_driver_sql('SELECT pedagogical_state FROM lesson_sessions').scalar()
        conn.exec_driver_sql('INSERT INTO study_schedule (child_id, subject_id, weekday) VALUES (1, 1, 0)')
        try: migration.downgrade()
        except RuntimeError: pass
        else: raise AssertionError('Downgrade destroyed a study plan')
        conn.exec_driver_sql('DELETE FROM study_schedule')
        migration.downgrade()
        assert conn.exec_driver_sql('SELECT name FROM children').scalar() == 'A'
        migration.upgrade()


if __name__ == '__main__' and '--verify' in sys.argv:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    verify()
