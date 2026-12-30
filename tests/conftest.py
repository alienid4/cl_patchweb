import os
import tempfile

import pytest

# 在 git 掛勾裡跑測試（pre-commit，尤其 worktree commit）會帶 GIT_DIR／GIT_INDEX_FILE，有些測試在暫存資料夾下 git 指令，
# 不清掉就會打到真的 repo（2026-12-30 實際發生：共用設定變成 core.bare=true、暫存區被蓋掉）。GIT_ 開頭一律清掉。
for _k in [k for k in os.environ if k.startswith("GIT_")]:
    del os.environ[_k]

# 測試一律用暫存資料夾：預設 DB、附件、刪批次前的備份都不落在 APP/data（要在 import webvuln 之前設）
_TMP_DATA = tempfile.mkdtemp(prefix="webvuln_test_")
os.environ["WEBVULN_DB_URL"] = "sqlite:///" + os.path.join(_TMP_DATA, "vuln.db").replace("\\", "/")
os.environ["WEBVULN_UPLOAD_DIR"] = os.path.join(_TMP_DATA, "uploads")

# 測試不啟動每週自動寄信的背景執行緒（它會連真實 DB；2026-10-27）
os.environ.setdefault("WEBVULN_AUTO_MAIL_THREAD", "0")
from sqlalchemy.orm import Session, sessionmaker

from webvuln.db import _make_engine
from webvuln.models import Base


@pytest.fixture
def engine(tmp_path):
    eng = _make_engine(f"sqlite:///{(tmp_path / 't.db').as_posix()}")
    Base.metadata.create_all(eng)
    yield eng
    eng.dispose()


@pytest.fixture
def session(engine) -> Session:
    factory = sessionmaker(bind=engine, expire_on_commit=False, class_=Session)
    s = factory()
    try:
        yield s
    finally:
        s.close()


@pytest.fixture(autouse=True)
def _default_noauth():
    """測試預設免登入模式(寫入放行),讓多數測試可直接匯入/建資料;
    驗證 auth 閘門的測試自行 monkeypatch config.NO_AUTH=False。"""
    from webvuln import config
    old = config.NO_AUTH
    config.NO_AUTH = True
    try:
        yield
    finally:
        config.NO_AUTH = old


@pytest.fixture
def client(engine):
    """TestClient，DB 依賴覆寫成測試用 engine（不碰真實 DB）。"""
    from fastapi.testclient import TestClient

    from webvuln import main as m

    factory = sessionmaker(bind=engine, expire_on_commit=False, class_=Session)

    def _get_db():
        db = factory()
        try:
            yield db
        finally:
            db.close()

    m.app.dependency_overrides[m.get_db] = _get_db
    with TestClient(m.app) as c:
        yield c
    m.app.dependency_overrides.clear()


@pytest.fixture(autouse=True)
def _clear_snapshot_cache():
    """開頁快照有伺服器端快取（以批次為鍵）；每個測試是新的 DB，先清掉避免跨測試命中。"""
    from webvuln import query
    query._SNAP_CACHE.clear()
    yield
    query._SNAP_CACHE.clear()


@pytest.fixture(autouse=True)
def _rules_gate(request, monkeypatch):
    """V2.110「規則未重算不寄信」閘門：舊的寄信測試匯入時沒帶規則版本，預設關閉閘門；
    要測閘門本身的測試加 @pytest.mark.rules_gate。"""
    if request.node.get_closest_marker("rules_gate"):
        return
    from webvuln import automail
    monkeypatch.setattr(automail, "_rules_stale", lambda db: None)


@pytest.fixture
def super_login(client, engine):
    """真的登入的最高管理員（一般系統設定等端點不接受免登入匿名，V2.114）。"""
    from sqlalchemy.orm import Session, sessionmaker

    from webvuln import security
    fac = sessionmaker(bind=engine, expire_on_commit=False, class_=Session)
    with fac() as s:
        security.create_user(s, "su_fixture", "pw12345", role="super_admin", display_name="測試管理員")
    assert client.post("/api/login", json={"username": "su_fixture", "password": "pw12345"}).status_code == 200
    return client


@pytest.fixture
def legacy_cross_dept(monkeypatch):
    """W26 起批次修改／單筆編輯不能改到別部門（一律走轉單）。掛這個的測試是在驗「改過部門的資料」之後的
    還原／快照行為（W26 之前做的批次仍要能復原），所以暫時拿掉那道擋。擋本身在 test_transfer.py 驗。"""
    from webvuln import transfers
    monkeypatch.setattr(transfers, "cross_department_error", lambda *a, **k: None)


def seed_owners(engine, *names):
    """W25-F2 起換負責人只認名錄：放幾位手動新增的人（不算「名錄啟用」、沒有信箱，不影響其他行為）。"""
    from webvuln.models import DirectoryEntry
    with sessionmaker(bind=engine, expire_on_commit=False, class_=Session)() as s:
        for i, n in enumerate(names):
            s.add(DirectoryEntry(kind="person", source="manual", employee_id="T%03d" % i, chinese_name=n,
                                 display_name=n, enabled=True))
        s.commit()
