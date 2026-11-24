"""V2.112 AD 部門 → Excel 部門短名自動對應（虛構部門／人名，網域 corp.test）。"""
import datetime as dt

import pytest

from webvuln import ad, adimport, appsettings, config, deptmap, importer, mailer
from webvuln.models import User
from webvuln.schemas import FindingIn, ImportIn

KNOWN = ["資訊架構部", "架構部", "網路部", "系統部"]


@pytest.mark.parametrize("raw,want", [
    ("資訊管理處資訊架構部(6110000)", "資訊管理處資訊架構部"),
    ("資訊管理處資訊架構部（6110000）", "資訊管理處資訊架構部"),
    ("  資訊管理處 資訊架構部 （611）  ", "資訊管理處資訊架構部"),
    ("網路部", "網路部"), ("", ""), (None, ""),
])
def test_norm_dept(raw, want):
    assert deptmap.norm_dept(raw) == want


def test_longest_match_and_exact():
    assert deptmap.map_ad_department("資訊管理處資訊架構部(6110000)", KNOWN) == ("資訊架構部", "結尾相符")
    assert deptmap.map_ad_department("網路部（123）", KNOWN) == ("網路部", "相同")


def test_same_string_with_spaces_not_ambiguous():
    assert deptmap.map_ad_department("資訊處甲乙部(1)", ["甲乙部", " 甲乙部 "]) == ("甲乙部", "結尾相符")


def test_ambiguous_two_candidates():
    # 兩個不同的部門名，去掉代碼後一樣長、都符合 → 不猜
    d = deptmap.map_detail("總處營運部", ["營運部", "營運部（舊）"])
    assert d["mapped"] is None and d["reason"] == "多於一個" and len(d["candidates"]) == 2


def test_no_match():
    assert deptmap.map_ad_department("人資處招募部(9)", KNOWN) == (None, "對不到")
    assert deptmap.map_ad_department("", KNOWN)[0] is None


def test_apply_department_rules():
    u = User(username="x", display_name="陳小美")
    assert deptmap.apply_department(u, "資訊管理處資訊架構部(6110000)", KNOWN) == "資訊架構部"
    assert u.department == "資訊架構部" and u.department_source == "ad_auto" and u.ad_department.endswith("(6110000)")
    deptmap.apply_department(u, "資訊管理處網路部(1)", KNOWN)      # 上次是自動 → 跟著改
    assert u.department == "網路部"
    m = User(username="m", display_name="王大同", department="手填部", department_source="manual")
    deptmap.apply_department(m, "資訊管理處網路部(1)", KNOWN)
    assert m.department == "手填部" and m.ad_department == "資訊管理處網路部(1)"
    legacy = User(username="l", display_name="李小華", department="舊部門")   # 來源不明 → 視同手填
    deptmap.apply_department(legacy, "資訊管理處網路部(1)", KNOWN)
    assert legacy.department == "舊部門"
    empty = User(username="e", display_name="趙主管")
    deptmap.apply_department(empty, "人資處招募部(9)", KNOWN)           # 對不到 → 留空
    assert empty.department is None and empty.ad_department == "人資處招募部(9)"


def _batch(session, dept="資訊架構部", owner="陳小美", extra_depts=()):
    fs = [FindingIn(sheet_key="s", close_status="未結案", department=dept, host="h0", plugin_id="p0",
                    severity="High", owner=owner, remediation_due="2026-10-01")]
    fs += [FindingIn(sheet_key="s", close_status="未結案", department=d, host="h%d" % (i + 1), plugin_id="p",
                     severity="Low", owner="某人", remediation_due="2026-10-01") for i, d in enumerate(extra_depts)]
    importer.create_batch(session, ImportIn(findings=fs))
    session.commit()


def test_known_departments_include_auto_mail_settings(session, monkeypatch):
    from webvuln import automail
    _batch(session)
    monkeypatch.setattr(automail, "get_settings", lambda db: {"departments": [{"department": "設定部"}, {"department": ""}]})
    assert set(deptmap.known_departments(session)) == {"資訊架構部", "設定部"}


class _FakeConn:
    def unbind(self):
        pass


def _ad(monkeypatch, dept):
    monkeypatch.setattr(appsettings, "get_ad_config", lambda s: {"enabled": True, "base_dn": "dc=corp,dc=test"})
    monkeypatch.setattr(ad, "_bind", lambda cfg, login, pw: (True, _FakeConn(), None))
    monkeypatch.setattr(ad, "_lookup_attrs", lambda cfg, conn, login: {"name": "陳小美", "department": dept,
                                                                       "email": "amy@corp.test"})


def test_login_sets_dept_when_empty_and_keeps_manual(client, session, monkeypatch):
    _batch(session)
    monkeypatch.setattr(config, "NO_AUTH", False)
    _ad(monkeypatch, "資訊管理處資訊架構部(6110000)")
    assert client.post("/api/login", json={"username": "A001", "password": "pw"}).status_code == 200
    session.expire_all()
    u = session.query(User).filter_by(username="A001").one()
    assert u.department == "資訊架構部" and u.department_source == "ad_auto"
    assert u.ad_department == "資訊管理處資訊架構部(6110000)"
    # 帳號與權限手填 → 之後登入不覆蓋
    from webvuln import security
    security.create_user(session, "s1", "pw12345", role="super_admin", display_name="管理員")
    client.post("/api/logout")
    assert client.post("/api/login", json={"username": "s1", "password": "pw12345"}).status_code == 200
    assert client.post("/api/users/%d/role" % u.id, json={"department": "手填部"}).status_code == 200
    client.post("/api/logout")
    client.post("/api/login", json={"username": "A001", "password": "pw"})
    session.expire_all()
    u = session.query(User).filter_by(username="A001").one()
    assert u.department == "手填部" and u.department_source == "manual"
    assert config.canon_role(u.role) == config.ROLE_USER   # 不會自動給窗口角色


def test_import_mismatch_uses_mapped_dept(session):
    # 弱點部門「架構部」：舊的互相包含會誤判符合；對應結果是更長的「資訊架構部」→ 部門不符
    _batch(session, dept="架構部", extra_depts=("資訊架構部",))
    rows = [{"employeeID": "1001", "SamAccountName": "s1", "DisplayName": "陳小美 AMY", "mail": "amy@corp.test",
             "department": "資訊管理處資訊架構部(6110000)", "manager": "", "Enabled": "TRUE"}]
    pv = adimport.run_import(session, rows, "ad.csv", "admin")
    assert [a["name"] for a in pv["ambiguous"]] == ["陳小美"] and "部門不符" in pv["ambiguous"][0]["reason"]
    assert pv["dept_map"][0]["mapped"] == "資訊架構部" and pv["dept_map"][0]["count"] == 1
    # 部門對得上 → 自動對上，只收信帳號的部門也寫成短名
    session.query(User).delete()
    session.commit()
    _batch(session, dept="資訊架構部")
    rep = adimport.run_import(session, rows, "ad.csv", "admin", apply=True,
                              token=adimport.run_import(session, rows, "ad.csv", "admin")["token"])
    assert [m["name"] for m in rep["matched"]] == ["陳小美"]
    u = session.query(User).filter_by(username="mail:陳小美").one()
    assert u.department == "資訊架構部" and u.department_source == "ad_auto"


def test_import_unmappable_falls_back_to_containment(session):
    _batch(session, dept="財務部")
    rows = [{"employeeID": "1001", "SamAccountName": "s1", "DisplayName": "陳小美", "mail": "amy@corp.test",
             "department": "總處財務部第一科", "manager": "", "Enabled": "TRUE"}]
    pv = adimport.run_import(session, rows, "ad.csv", "admin")
    assert [m["name"] for m in pv["matched"]] == ["陳小美"]       # 對不到短名 → 互相包含仍算符合
    assert pv["dept_map"][0]["mapped"] == "" and pv["dept_map"][0]["reason"] == "對不到"


def test_window_resolution_after_mapping(session):
    _batch(session, owner="無信箱者")
    w = User(username="win", display_name="王大同", email="win@corp.test", role=config.ROLE_DEPT_ADMIN, is_active=True)
    deptmap.apply_department(w, "資訊管理處資訊架構部(6110000)", deptmap.known_departments(session))
    session.add(w)
    session.commit()
    to, mode, reason = mailer._resolve_recipient(session, "無信箱者", "資訊架構部", {})
    assert to == "win@corp.test" and mode == "fallback"


def test_legacy_cleanup_idempotent(engine, session):
    from webvuln import db as dbmod
    from webvuln.models import AuditLog
    _batch(session)
    session.add_all([
        User(username="a", display_name="甲", department="資訊管理處資訊架構部(6110000)"),               # 長名、來源不明 → 改
        User(username="b", display_name="乙", department="資訊處資訊架構部", ad_department="資訊處資訊架構部"),  # 等於原始 AD 值 → 改
        User(username="c", display_name="丙", department="資訊管理處資訊架構部(6110000)", department_source="manual"),  # 手填 → 不碰
        User(username="d", display_name="丁", department="資訊架構部"),                                   # 一般短名 → 不碰
        User(username="e", display_name="戊", department="人資處招募部(9)"),                               # 對不到 → 不動
    ])
    session.commit()
    dbmod.init_db(engine)
    dbmod.init_db(engine)   # 第二次不再改
    session.expire_all()
    u = {x.username: x for x in session.query(User).all()}
    assert (u["a"].department, u["a"].department_source, u["a"].ad_department) == ("資訊架構部", "ad_auto", "資訊管理處資訊架構部(6110000)")
    assert (u["b"].department, u["b"].department_source) == ("資訊架構部", "ad_auto")
    assert u["c"].department == "資訊管理處資訊架構部(6110000)" and u["c"].department_source == "manual"
    assert u["d"].department == "資訊架構部" and u["d"].department_source is None
    assert u["e"].department == "人資處招募部(9)" and u["e"].department_source is None
    logs = session.query(AuditLog).filter_by(action="dept_legacy_cleanup").all()
    assert len(logs) == 1 and "2 筆" in logs[0].detail
