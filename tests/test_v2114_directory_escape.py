"""V2.114 名錄的出路：AD 登入自動加入名錄、最高管理員手動新增、名錄過舊提醒（虛構資料、corp.test）。"""
import datetime as dt

import pytest
from sqlalchemy.orm import Session, sessionmaker

from webvuln import ad, adimport, appsettings, config, directory, importer, security
from webvuln.models import AuditLog, DirectoryEntry, User
from webvuln.schemas import FindingIn, ImportIn

MON = dt.datetime(2026, 10, 26, 8, 0)
DEPT = "資訊架構部"


def _r(emp, name, mail, dept="資訊處資訊架構部(1)", enabled="TRUE"):
    return {"employeeID": emp, "SamAccountName": "s" + emp, "DisplayName": name, "mail": mail,
            "department": dept, "manager": "", "Enabled": enabled}


def _rows():
    return [_r("90000001", "陳小美 AMY", "amy@corp.test"), _r("90000005", "趙主管", "boss@corp.test")]


def _batch(session):
    importer.create_batch(session, ImportIn(findings=[FindingIn(sheet_key="s", close_status="未結案", department=d,
                                                                host="h%d" % i, plugin_id="p", owner="陳小美")
                                                      for i, d in enumerate((DEPT, "網路部"))]))
    session.commit()


def _apply(session, rows, now=MON):
    pv = adimport.run_import(session, rows, "ad.csv", "admin", now=now)
    return adimport.run_import(session, rows, "ad.csv", "admin", apply=True, token=pv["token"], now=now)


class _Conn:
    def unbind(self):
        pass


def _ad(monkeypatch, attrs):
    monkeypatch.setattr(appsettings, "get_ad_config", lambda s: {"enabled": True, "base_dn": "dc=corp,dc=test"})
    monkeypatch.setattr(ad, "_bind", lambda cfg, login, pw: (True, _Conn(), None))
    monkeypatch.setattr(ad, "_lookup_attrs", lambda cfg, conn, login: dict(attrs))


@pytest.fixture
def real(client, engine):
    f = sessionmaker(bind=engine, expire_on_commit=False, class_=Session)
    with f() as s:
        security.create_user(s, "sa1", "pw12345", role="super_admin", display_name="管理甲")
    assert client.post("/api/login", json={"username": "sa1", "password": "pw12345"}).status_code == 200
    return client


# ── AD 登入自動加入名錄 ──
def test_login_upserts_new_hire(client, session, monkeypatch):
    _batch(session)
    _apply(session, _rows())
    monkeypatch.setattr(config, "NO_AUTH", False)
    _ad(monkeypatch, {"name": "林新人 NEW", "department": "資訊處資訊架構部(1)", "email": "new@corp.test", "employee_id": "90000099"})
    assert client.post("/api/login", json={"username": "snew", "password": "pw"}).status_code == 200
    session.expire_all()
    e = session.query(DirectoryEntry).filter_by(employee_id="90000099").one()
    assert (e.chinese_name, e.department, e.email, e.enabled, e.source) == ("林新人", DEPT, "new@corp.test", True, "ad_login")
    assert e.last_seen is not None


def test_login_never_downgrades_ad_import_row(client, session, monkeypatch):
    _batch(session)
    _apply(session, _rows())
    monkeypatch.setattr(config, "NO_AUTH", False)
    _ad(monkeypatch, {"name": "陳小美", "department": "別處別部(9)", "email": "old@corp.test", "employee_id": "90000001"})
    assert client.post("/api/login", json={"username": "s90000001", "password": "pw"}).status_code == 200
    session.expire_all()
    e = session.query(DirectoryEntry).filter_by(employee_id="90000001").one()
    assert (e.email, e.department, e.source) == ("amy@corp.test", DEPT, "ad_import") and e.last_seen is not None


def test_login_upsert_failure_does_not_block_login(client, session, monkeypatch):
    monkeypatch.setattr(config, "NO_AUTH", False)
    _ad(monkeypatch, {"name": "林新人", "employee_id": "90000099"})

    def boom(*a, **k):
        raise RuntimeError("x")
    monkeypatch.setattr(directory, "upsert_from_login", boom)
    assert client.post("/api/login", json={"username": "snew", "password": "pw"}).status_code == 200


# ── 手動新增 ──
def test_manual_add_validation_uniqueness_audit(real, session):
    _batch(session)
    _apply(session, _rows())
    url = "/api/directory/persons"
    ok = {"name": "林新人", "employee_id": "N0001", "department": DEPT, "email": "new@corp.test"}
    for bad in (dict(ok, name="NEW"), dict(ok, employee_id="N-0001"), dict(ok, employee_id=""),
                dict(ok, email="a@corp.test; b@corp.test"), dict(ok, department="亂打部"), dict(ok, employee_id="90000001")):
        assert real.post(url, json=bad).status_code == 400, bad
    assert real.post(url, json=dict(ok, phone="1")).status_code == 422
    r = real.post(url, json=ok)
    assert r.status_code == 200 and r.json()["source"] == "manual"
    assert real.post(url, json=dict(ok, name="林別人")).status_code == 400          # 員編重複
    pid = r.json()["id"]
    assert real.post(url, json=dict(ok, id=pid, enabled=False)).status_code == 200    # 可停用
    ad_id = session.query(DirectoryEntry).filter_by(employee_id="90000001").one().id
    assert real.post(url, json=dict(ok, id=ad_id, employee_id="90000001")).status_code == 400   # AD 來的不能手改
    assert session.query(AuditLog).filter_by(action="directory_person_save").count() == 2
    assert [i["name"] for i in real.get("/api/directory/search", params={"q": "林新人"}).json()["items"]] == []   # 停用不列


def test_manual_add_super_admin_only(client, session, engine, monkeypatch):
    _batch(session)
    _apply(session, _rows())
    body = {"name": "林新人", "employee_id": "N0001", "department": DEPT, "email": "new@corp.test"}
    assert client.post("/api/directory/persons", json=body).status_code == 401      # 免登入匿名
    f = sessionmaker(bind=engine, expire_on_commit=False, class_=Session)
    with f() as s:
        security.create_user(s, "d1", "pw12345", role="dept_admin", display_name="窗口", department=DEPT)
    monkeypatch.setattr(config, "NO_AUTH", False)
    client.post("/api/login", json={"username": "d1", "password": "pw12345"})
    assert client.post("/api/directory/persons", json=body).status_code == 403


def test_import_merges_manual_and_keeps_absent_manual(real, session):
    _batch(session)
    _apply(session, _rows())
    real.post("/api/directory/persons", json={"name": "林新人", "employee_id": "N0001", "department": DEPT, "email": "new@corp.test"})
    real.post("/api/directory/persons", json={"name": "張臨時", "employee_id": "N0002", "department": DEPT, "email": "tmp@corp.test"})
    rep = _apply(session, _rows() + [_r("N0001", "林新人 NEW", "new.ad@corp.test")])
    d = rep["directory"]
    assert d["manual_confirmed"] == [{"name": "林新人", "employee_id": "N0001"}]
    assert d["manual_absent"] == [{"name": "張臨時", "employee_id": "N0002"}] and d["disabled"] == 0
    session.expire_all()
    e1 = session.query(DirectoryEntry).filter_by(employee_id="N0001").one()
    e2 = session.query(DirectoryEntry).filter_by(employee_id="N0002").one()
    assert (e1.source, e1.email) == ("ad_import", "new.ad@corp.test")
    assert (e2.source, e2.enabled) == ("manual", True)


# ── 名錄過舊提醒 ──
def test_staleness_message_and_setting(client, session):
    _batch(session)
    _apply(session, _rows(), now=dt.datetime.now() - dt.timedelta(days=40))
    st = client.get("/api/directory/status").json()
    assert st["days_since_import"] == 40 and st["stale_days_limit"] == 30
    assert st["stale_warning"] == "名錄已 40 天未更新，新進同仁可請其 AD 登入一次或由管理員手動新增"
    assert "AD 登入一次" in st["not_found_hint"]
    assert client.post("/api/general-settings", json={"directory_stale_days": 60}).json()["directory_stale_days"] == 60
    assert client.get("/api/directory/status").json()["stale_warning"] == ""
    assert client.post("/api/general-settings", json={"directory_stale_days": 9999}).json()["directory_stale_days"] == 365


def test_login_reenables_disabled_person_then_import_wins(client, session, monkeypatch):
    _batch(session)
    _apply(session, _rows() + [_r("90000007", "李回任", "back@corp.test", enabled="FALSE")])
    monkeypatch.setattr(config, "NO_AUTH", False)
    _ad(monkeypatch, {"name": "李回任", "department": "資訊處資訊架構部(1)", "email": "back@corp.test", "employee_id": "90000007"})
    assert client.post("/api/login", json={"username": "s90000007", "password": "pw"}).status_code == 200
    session.expire_all()
    e = session.query(DirectoryEntry).filter_by(employee_id="90000007").one()
    assert e.enabled is True and e.source == "ad_import" and e.last_seen is not None
    a = session.query(AuditLog).filter_by(action="directory_login_reenable").all()
    assert len(a) == 1 and "AD 登入成功，恢復在職" in a[0].detail
    _apply(session, _rows() + [_r("90000007", "李回任", "back@corp.test", enabled="FALSE")], now=dt.datetime.now())
    session.expire_all()
    assert session.query(DirectoryEntry).filter_by(employee_id="90000007").one().enabled is False
