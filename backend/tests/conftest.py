import os
import sys
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND))

os.environ.setdefault("DATABASE_URL", "sqlite+pysqlite:///:memory:")
os.environ.setdefault("REDIS_URL", "redis://localhost:6379/15")
os.environ.setdefault("JWT_SECRET", "test-secret-at-least-32-characters-long-xx")
os.environ.setdefault("JWT_ISSUER", "yangfan-11-sundial-shadow-test")

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from migrations.bootstrap import migrate
from src.config import settings
from src.models.account import Account
from src.utils.passwords import hash_password


class FakeRedis:
    def __init__(self):
        self.keys = {}

    def pipeline(self):
        outer = self

        class Pipe:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def lpush(self, key, value):
                outer.keys.setdefault(key, []).insert(0, value)

            def ltrim(self, key, start, end):
                outer.keys[key] = outer.keys[key][: end + 1]

            def execute(self):
                return True

        return Pipe()

    def ping(self):
        return True


@pytest.fixture
def db_env(tmp_path, monkeypatch):
    engine = create_engine(
        "sqlite+pysqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    migrate(engine)
    Session = sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(settings, "engine", engine)
    monkeypatch.setattr(settings, "Session", Session)
    monkeypatch.setattr(settings, "ARTIFACTS", tmp_path / "artifacts")
    (tmp_path / "artifacts").mkdir()
    fake = FakeRedis()
    monkeypatch.setattr(settings, "redis", fake)

    # 其它模块在 import 时已绑定 Session/redis，需要逐一替换。
    from src.services import datasets as datasets_svc
    from src.services import executor, recalls, runs
    monkeypatch.setattr(datasets_svc, "Session", Session)
    monkeypatch.setattr(executor, "Session", Session)
    monkeypatch.setattr(executor, "ARTIFACTS", settings.ARTIFACTS)
    monkeypatch.setattr(runs, "Session", Session)
    monkeypatch.setattr(runs, "redis", fake)
    monkeypatch.setattr(recalls, "Session", Session)
    monkeypatch.setattr(recalls, "redis", fake)

    from src.services import audit, reviews
    from src.controllers import workspace as workspace_ctrl
    from src.business import routes as domain_routes
    monkeypatch.setattr(audit, "Session", Session)
    monkeypatch.setattr(reviews, "Session", Session)
    monkeypatch.setattr(workspace_ctrl, "Session", Session)
    monkeypatch.setattr(domain_routes, "Session", Session)

    from src.services import auth as auth_svc
    from src import main as main_mod
    monkeypatch.setattr(auth_svc, "Session", Session)
    monkeypatch.setattr(main_mod, "Session", Session)
    monkeypatch.setattr(main_mod, "engine", engine)
    monkeypatch.setattr(main_mod, "redis", fake)

    with Session.begin() as db:
        for role in ("analyst", "reviewer", "viewer"):
            db.add(Account(email=f"{role}@demo.local", role=role, password_hash=hash_password("pw-2026-demo")))
    return Session, fake
