"""V2.113 員工名錄：負責人只能從 AD 名錄挑；群組信箱；部門窗口（收件人）從名錄挑、跟角色脫鉤。
全部虛構姓名、corp.test、假部門代碼。"""
import datetime as dt
import email
import os

import pytest
from sqlalchemy.orm import Session, sessionmaker

from webvuln import adimport, appsettings, automail, config, directory, importer, mailer, security
from webvuln.models import DirectoryEntry, Finding, User
from webvuln.schemas import FindingIn, ImportIn

MON = dt.datetime(2026, 10, 26, 8, 0)
TODAY = MON.date()
DEPT = "資訊架構部"
COLS = list(adimport.FIELDS)


def _r(emp, name, mail, dept="資訊處資訊架構部(1)", enabled="TRUE", mgr=""):
    return {"employeeID": emp, "SamAccountName": "s" + emp, "DisplayName": name, "mail": mail,
            "department": dept, "manager": mgr, "Enabled": enabled}


def _rows():
    return [_r("9001", "陳小美 AMY", "amy@corp.test", mgr="CN=趙主管,OU=x"),
            _r("9002", "王小明", "ming1@corp.test", dept="資訊處網路部(2)"),
            _r("9003", "王小明 MING", "ming2@corp.test", dept="資訊處系統部(3)"),
            _r("9004", "李停用", "gone@corp.test", enabled="FALSE"),
            _r("9005", "趙主管", "boss@corp.test"),
            _r("9006", "林窗口", "win@corp.test")]


def _batch(session, owners=("陳小美",), dept=DEPT, extra=("網路部", "系統部")):
    fs = [FindingIn(sheet_key="s", close_status="未結案", department=dept, host="h%d" % i, plugin_id="p%d" % i,
                    severity="High", owner=o, remediation_due=(TODAY - dt.timedelta(days=5)).isoformat())
          for i, o in enumerate(owners)]
    fs += [FindingIn(sheet_key="s", close_status="未結案", department=d, host="x%d" % i, plugin_id="q", severity="Low",
                     owner="某人", remediation_due="2026-12-01") for i, d in enumerate(extra)]
    importer.create_batch(session, ImportIn(findings=fs))
    session.commit()


def _apply(session, rows):
    pv = adimport.run_import(session, rows, "ad.csv", "admin", now=MON)
    return adimport.run_import(session, rows, "ad.csv", "admin", apply=True, token=pv["token"], now=MON)


def _ids(session):
    return {f.host: f.id for f in session.query(Finding).all()}


# ── 名錄刷新 ──
def test_directory_refresh_from_import_incl_disabled(session, engine):
    _batch(session)
    pv = adimport.run_import(session, _rows() + [dict(_r("9007", "張錯誤", "bad mail"))], "ad.csv", "admin", now=MON)
    assert session.query(DirectoryEntry).count() == 0          # 預覽不寫
    rep = _apply(session, _rows())
    assert rep["directory"]["added"] == 6
    d = {e.employee_id: e for e in session.query(DirectoryEntry).all()}
    assert d["9004"].enabled is False and d["9001"].enabled is True
    assert d["9001"].chinese_name == "陳小美" and d["9001"].department == "資訊架構部"
    assert d["9001"].manager_email == "boss@corp.test"
    # 下次匯入少一人（少量）→ 標停用；不刪
    rep = _apply(session, [x for x in _rows() if x["employeeID"] != "9006"])
    session.expire_all()
    assert session.query(DirectoryEntry).filter_by(employee_id="9006").one().enabled is False
    assert rep["directory"]["disabled"] == 1


def test_directory_partial_file_does_not_disable(session):
    _batch(session)
    rows = _rows() + [_r("80%02d" % i, "測員%s" % "甲乙丙丁戊己庚辛壬癸"[i], "t%d@corp.test" % i) for i in range(10)]
    _apply(session, rows)
    rep = _apply(session, rows[:2])
    assert rep["directory"]["disable_skipped"] and rep["warnings"]
    session.expire_all()
    assert session.query(DirectoryEntry).filter_by(employee_id="8005").one().enabled is True


def test_directory_never_stores_phone(client, session, engine):
    _batch(session)
    pv = client.post("/api/users/ad-import", json={"columns": COLS, "rows": _rows()}).json()
    assert client.post("/api/users/ad-import", json={"columns": COLS, "rows": _rows(), "apply": True,
                                                     "token": pv["token"]}).status_code == 200
    assert client.post("/api/users/ad-import", json={"columns": COLS + ["Phone"],
                                                     "rows": [dict(x, Phone="0912-000-111") for x in _rows()]}).status_code == 422
    engine.dispose()
    for f in (engine.url.database, engine.url.database + "-wal"):
        if os.path.exists(f):
            assert b"0912-000-111" not in open(f, "rb").read()


# ── 搜尋 ──
def test_search_ranking_limit_masking(client, session):
    _batch(session)
    _apply(session, _rows() + [_r("70%02d" % i, "王小" + chr(0x4E00 + i), "w%d@corp.test" % i)
                               for i in range(22)])
    items = client.get("/api/directory/search", params={"q": "王小明"}).json()["items"]
    assert [i["name"] for i in items[:2]] == ["王小明", "王小明"]          # 同名兩位都列、附部門
    assert {i["department"] for i in items[:2]} == {"網路部", "系統部"}
    assert len(client.get("/api/directory/search", params={"q": "王小"}).json()["items"]) == 20
    assert all(i["name"] != "李停用" for i in client.get("/api/directory/search", params={"q": "李停用"}).json()["items"])


def test_search_masking_and_login_required(client, session, engine, monkeypatch):
    _batch(session)
    _apply(session, _rows())
    f = sessionmaker(bind=engine, expire_on_commit=False, class_=Session)
    with f() as s:
        security.create_user(s, "u1", "pw12345", role="user", display_name="甲")
        security.create_user(s, "s1", "pw12345", role="super_admin", display_name="乙")
    monkeypatch.setattr(config, "NO_AUTH", False)
    assert client.get("/api/directory/search", params={"q": "陳小美"}).status_code == 401
    client.post("/api/login", json={"username": "u1", "password": "pw12345"})
    it = client.get("/api/directory/search", params={"q": "陳小美"}).json()["items"][0]
    assert it["employee_id"].endswith("9001") and it["email"] == ""
    assert client.get("/api/directory").status_code == 403
    client.post("/api/logout")
    client.post("/api/login", json={"username": "s1", "password": "pw12345"})
    it = client.get("/api/directory/search", params={"q": "陳小美"}).json()["items"][0]
    assert it["employee_id"] == "9001" and it["email"] == "amy@corp.test"
    assert client.get("/api/directory").status_code == 200


def test_masking_long_id():
    assert directory._mask("12345678", False) == "****5678" and directory._mask("12345678", True) == "12345678"


# ── 群組 ──
def test_group_mail_resolution(client, session):
    _batch(session, owners=("DBA",))
    _apply(session, _rows())
    assert client.post("/api/directory/groups", json={"name": "DBA", "email": "bad"}).status_code == 400
    r = client.post("/api/directory/groups", json={"name": "DBA", "email": "dba@corp.test", "department": DEPT})
    assert r.status_code == 200
    assert client.post("/api/directory/groups", json={"name": "DBA", "email": "x@corp.test"}).status_code == 400   # 重複
    rr = mailer.resolve_recipients(session, "DBA", DEPT, {})
    assert rr["to"] == ["dba@corp.test"] and rr["mode"] == "send" and rr["rule"].startswith("群組信箱")
    assert [i["kind"] for i in client.get("/api/directory/search", params={"q": "DBA"}).json()["items"]] == ["group"]


# ── 後端驗證 ──
def test_overlay_rejects_unknown_owner_and_department(client, session):
    _batch(session)
    _apply(session, _rows())
    fid = _ids(session)["h0"]
    url = "/api/findings/%d/overlay" % fid
    r = client.post(url, json={"set_owner": True, "owner": "陳小美X"})
    assert r.status_code == 400 and r.json()["detail"] == directory.OWNER_REQUIRED
    assert client.post(url, json={"set_owner": True, "owner": "李停用"}).status_code == 400        # 停用不行
    assert client.post(url, json={"set_owner": True, "owner": "陳小美"}).status_code == 200        # 不變／名錄有
    assert client.post(url, json={"set_owner": True, "owner": "王小明"}).status_code == 400        # 同名多人要挑
    r = client.post(url, json={"set_owner": True, "owner": "王小明", "owner_pick": "9003"})
    assert r.status_code == 200 and r.json()["owner_link"] == "已建只收信帳號"
    u = session.query(User).filter_by(username="mail:王小明").one()
    assert u.employee_id == "9003" and u.email == "ming2@corp.test"
    assert client.post(url, json={"set_owner": True, "owner": ""}).status_code == 200              # 清除放行
    assert client.post(url, json={"set_department": True, "department": "亂打部"}).status_code == 400
    assert client.post(url, json={"set_department": True, "department": "網路部"}).status_code == 200
    assert client.post(url, json={"set_department": True, "department": "網路部"}).status_code == 200   # 不變


def test_bulk_overlay_rejects_unknown_owner(client, session):
    _batch(session, owners=("陳小美", "陳小美"))
    _apply(session, _rows())
    ids = [_ids(session)["h0"], _ids(session)["h1"]]
    r = client.post("/api/findings/bulk-overlay", json={"ids": ids, "set_owner": True, "owner": "陳小美X"}).json()
    assert r["applied"] == 0 and all(f["error"] == directory.OWNER_REQUIRED for f in r["failed"])
    r = client.post("/api/findings/bulk-overlay", json={"ids": ids, "set_owner": True, "owner": "趙主管"}).json()
    assert r["applied"] == 2 and r["owner_link"] == "已建只收信帳號"
    r = client.post("/api/findings/bulk-overlay", json={"ids": ids, "set_department": True, "department": "亂打部"}).json()
    assert r["applied"] == 0


def test_free_text_when_directory_empty(client, session):
    _batch(session)
    assert client.get("/api/directory/status").json() == {"persons": 0, "groups": 0, "active": False,
                                                          "warning": "尚未匯入 AD 名單，負責人無法驗證"}
    fid = _ids(session)["h0"]
    assert client.post("/api/findings/%d/overlay" % fid, json={"set_owner": True, "owner": "隨便打"}).status_code == 200
    assert client.post("/api/findings/%d/overlay" % fid, json={"set_department": True, "department": "新部門"}).status_code == 200


# ── 部門窗口（收件人）──
@pytest.fixture
def smtp(monkeypatch):
    sent = []

    class _Fake:
        def __init__(self, *a, **k):
            pass

        def starttls(self):
            pass

        def sendmail(self, frm, to, msg):
            sent.append({"env": list(to), "msg": email.message_from_string(msg)})
            return {}

        def quit(self):
            pass

    monkeypatch.setattr(automail.smtplib, "SMTP", _Fake)
    return sent


def _mail(session, windows=None, test_mode=False):
    appsettings.set_email_config(session, {"enabled": True, "smtp_host": "relay.test", "from_default": "sys@corp.test"})
    kw = {"enabled": True, "departments": [{"department": DEPT, "enabled": True, "cc": "", "escalate_cc": "",
                                            "windows": windows or [], "send_inventory": True, "send_dunning": True}]}
    if test_mode:
        kw.update(test_mode=True, test_addresses="t1@corp.test")
    automail.save_settings(session, kw, now=MON - dt.timedelta(days=7))


def _jobs(session):
    return automail.preview(session, MON)["jobs"]


def test_configured_window_used_for_inventory_and_fallback(session, smtp):
    _batch(session, owners=("無信箱者",))
    _apply(session, _rows())
    session.add(User(username="legacy", display_name="舊窗口", email="legacy@corp.test", department=DEPT,
                     role=config.ROLE_DEPT_ADMIN, is_active=True))
    session.add(User(username="admin", display_name="系統管理", email="admin@corp.test", role=config.ROLE_SUPER, is_active=True))
    session.commit()
    _mail(session, windows=[{"employee_id": "9006"}])
    inv = [j for j in _jobs(session) if j["kind"] == "inventory"][0]
    dun = [j for j in _jobs(session) if j["kind"] == "dunning"][0]
    assert inv["to"] == ["win@corp.test"] and inv["final_to_reason"].startswith("設定的部門窗口")
    assert dun["to"] == ["win@corp.test"] and dun["mode"] == "fallback" and "設定的部門窗口" in dun["final_to_reason"]
    # 挑當窗口不改角色
    assert session.query(User).filter_by(username="admin").one().role == config.ROLE_SUPER
    automail.tick(session, MON)
    assert any("win@corp.test" in m["env"] for m in smtp) and not any("legacy@corp.test" in m["env"] for m in smtp)


def test_legacy_role_window_when_none_configured(session):
    _batch(session, owners=("無信箱者",))
    _apply(session, _rows())
    session.add(User(username="legacy", display_name="舊窗口", email="legacy@corp.test", department=DEPT,
                     role=config.ROLE_DEPT_ADMIN, is_active=True))
    session.commit()
    _mail(session)
    inv = [j for j in _jobs(session) if j["kind"] == "inventory"][0]
    dun = [j for j in _jobs(session) if j["kind"] == "dunning"][0]
    assert inv["to"] == ["legacy@corp.test"] and inv["final_to_reason"].startswith("部門窗口帳號（舊設定）")
    assert dun["to"] == ["legacy@corp.test"] and "部門窗口帳號（舊設定）" in dun["final_to_reason"]


def test_disabled_window_skipped_with_reason(session):
    _batch(session, owners=("無信箱者",))
    _apply(session, _rows())
    _mail(session, windows=[{"employee_id": "9006"}])
    _apply(session, [x for x in _rows() if x["employeeID"] != "9006"] + [_r("9006", "林窗口", "win@corp.test", enabled="FALSE")])
    session.add(User(username="legacy", display_name="舊窗口", email="legacy@corp.test", department=DEPT,
                     role=config.ROLE_DEPT_ADMIN, is_active=True))
    session.commit()
    inv = [j for j in _jobs(session) if j["kind"] == "inventory"][0]
    assert inv["to"] == ["legacy@corp.test"] and "AD 已停用，略過" in inv["final_to_reason"]
    # 存檔時也不能挑停用者
    with pytest.raises(ValueError):
        _mail(session, windows=[{"employee_id": "9006"}])


def test_window_snapshot_refreshed_on_import(session):
    _batch(session)
    _apply(session, _rows())
    _mail(session, windows=[{"employee_id": "9006"}])
    rows = _rows()
    rows[-1]["mail"] = "win.new@corp.test"
    _apply(session, rows)
    w = automail.get_settings(session)["departments"][0]["windows"][0]
    assert w["email"] == "win.new@corp.test"


def test_window_test_mode_redirects(session, smtp):
    _batch(session, owners=("無信箱者",))
    _apply(session, _rows())
    _mail(session, windows=[{"employee_id": "9006"}], test_mode=True)
    automail.tick(session, MON)
    assert smtp and all(set(m["env"]) == {"t1@corp.test"} and not m["msg"].get("Cc") for m in smtp)
    inv = [j for j in _jobs(session) if j["kind"] == "inventory"][0]
    assert inv["final_to"] == ["t1@corp.test"] and "設定的部門窗口" in inv["final_to_reason"]
