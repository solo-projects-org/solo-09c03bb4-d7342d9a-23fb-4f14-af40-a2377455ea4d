"""pytest 公共夹具：每个测试使用独立临时 SQLite 库。"""
import sys
import tempfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


@pytest.fixture()
def client(monkeypatch):
    tmp = tempfile.TemporaryDirectory()
    db_path = Path(tmp.name) / "test.db"
    monkeypatch.setenv("APP_DB_PATH", str(db_path))

    # 延迟导入，确保环境变量先生效
    from app.db import init_db
    init_db()

    from fastapi.testclient import TestClient

    from app.main import app
    with TestClient(app) as c:
        yield c

    tmp.cleanup()


@pytest.fixture()
def conn():
    from app.db import get_connection
    c = get_connection()
    yield c
    c.close()
