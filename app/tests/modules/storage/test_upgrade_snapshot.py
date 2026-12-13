"""启动备份以实际落盘文件为准。"""
import sqlite3
from contextlib import closing
from types import SimpleNamespace

import pytest
from alembic import command
from alembic.config import Config
from neobot_contracts.ports.logging import NullLogger
from neobot_storage import engine


@pytest.fixture
def startup(tmp_path, monkeypatch):
    from neobot_app.bootstrap.parts import core_reuse as core

    monkeypatch.setattr(core, 'DATA_DIR', tmp_path)
    monkeypatch.setattr(core, 'build_storage', lambda url: None)
    factory = SimpleNamespace(get_logger=lambda name: NullLogger())
    path = tmp_path / 'neobot.db'
    return lambda: core._build_storage(path, engine.sqlite_url(path), factory)


def test_initial_and_current_have_no_snapshot(tmp_path, startup):
    startup()
    startup()
    assert not (tmp_path / 'db_backup').exists()


@pytest.mark.parametrize('interrupt', [False, True])
def test_multiple_revisions_one_snapshot(tmp_path, startup, monkeypatch, interrupt):
    from pathlib import Path
    from neobot_app.bootstrap.parts import core_reuse as core

    path = tmp_path / 'neobot.db'
    cfg = Config()
    cfg.set_main_option('script_location', str(Path(engine.__file__).parent / 'alembic'))
    cfg.set_main_option('sqlalchemy.url', engine.sqlite_url(path))
    cfg.attributes['configure_logging'] = False
    command.upgrade(cfg, '0030')
    if interrupt:
        def partial(url):
            command.upgrade(cfg, '0031')
            raise RuntimeError('interrupted')

        with monkeypatch.context() as patch:
            patch.setattr(core, 'run_migrations', partial)
            with pytest.raises(RuntimeError, match='interrupted'):
                startup()
    startup()
    startup()
    snapshot, = (tmp_path / 'db_backup').iterdir()
    with closing(sqlite3.connect(snapshot)) as db:
        assert db.execute('SELECT version_num FROM alembic_version').fetchone() == ('0030',)
    assert engine.pending_schema_upgrade(path) is None
