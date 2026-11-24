"""V2.111 匯入 AD 名單：負責人從沒登入也收得到催辦信；主管副本用負責人自己的 AD 主管。"""
import datetime as dt
import email

import pytest
from sqlalchemy.orm import Session, sessionmaker

from webvuln import adimport, appsettings, automail, config, importer, security
from webvuln.models import AuditLog, User
from webvuln.schemas import FindingIn, ImportIn

MON = dt.datetime(2026, 10, 26, 8, 0)
TODAY = MON.date()
DEPT = "資訊架構部"
MGR_DN = "CN=鄭建弘,OU=cs6000000,OU=Cathaysec,DC=cathaysec,DC=com,DC=tw"


def _row(emp, name, mail, dept="資訊架構部", mgr=MGR_DN, enabled="True", sam=None, **extra):
    r = {"employeeID": emp, "SamAccountName": sam or ("s" + str(emp)), "DisplayName": name, "mail": mail,
         "department": dept, "manager": mgr, "Enabled": enabled}
    r.update(extra)
    return r


def _base_rows():
    return [
        _row("1001", "簡美雪 MIYUKI", "miyuki@corp.test"),
        _row("1002", "林馥儀　EVELYN", "evelyn@corp.test"),          # 全形空白
        _row("1003", "黃昱森", "yusen@corp.test"),
        _row("1004", "王小明 MING", "ming1@corp.test", dept="網路部"),   # 同名 1
        _row("1005", "王小明", "ming2@corp.test", dept="系統部"),         # 同名 2
        _row("2000", "鄭建弘 JOHN", "boss@corp.test", mgr=""),           # 主管
        _row("", "svc_backup", ""),                                    # 服務帳號：沒員編沒信箱
        _row("1006", "李停用", "gone@corp.test", enabled="False"),       # 停用
        _row("1007", "張無信", ""),                                     # 沒信箱
    ]


def _load(session, owners=("簡美雪", "林馥儀", "黃昱森", "王小明", "張無信", "DBA")):
    fs = [FindingIn(sheet_key="s", close_status="未結案", department=DEPT, host="h%d" % i, plugin_id="p%d" % i,
                    severity="High", owner=o, remediation_due=(TODAY - dt.timedelta(days=5)).isoformat())
          for i, o in enumerate(owners)]
    importer.create_batch(session, ImportIn(findings=fs))
    session.commit()


def _users(session):
    return {u.display_name: u for u in session.query(User).all()}


# ── 名字抽取 ──
@pytest.mark.parametrize("raw,want", [
    ("簡美雪 MIYUKI", "簡美雪"), ("林馥儀 EVELYN", "林馥儀"), ("黃昱森", "黃昱森"),
    ("  黃昱森  ", "黃昱森"), ("林馥儀　EVELYN", "林馥儀"), ("簡美雪MIYUKI", "簡美雪"),
    ("　陳大文　", "陳大文"), ("svc_backup", ""), ("", ""), (None, ""), ("EVELYN 林馥儀", ""),
])
def test_chinese_name(raw, want):
    assert adimport.chinese_name(raw) == want


def test_manager_cn_and_enabled():
    assert adimport.manager_cn(MGR_DN) == "鄭建弘"
    assert adimport.manager_cn(r"CN=Lin\, Amy,OU=x") == "Lin, Amy"
    assert adimport.manager_cn("") == ""
    assert not adimport.is_enabled("FALSE") and not adimport.is_enabled(False) and not adimport.is_enabled("0")
    assert adimport.is_enabled("TRUE") and adimport.is_enabled(True) and adimport.is_enabled("")


def test_index_skips_disabled_and_no_mail():
    idx = adimport.build_index(_base_rows())
    sk = idx["skipped"]
    assert sk["disabled"] == 1 and sk["no_mail"] == 1 and sk["no_employee_id"] == 1
    assert "李停用" not in idx["by_name"] and "張無信" not in idx["by_name"]
    assert len(idx["by_name"]["王小明"]) == 2


# ── 匯入 ──
def test_import_unique_ambiguous_notfound(session):
    _load(session)
    rep = adimport.run_import(session, _base_rows(), "ad.csv", "admin", now=MON)
    m = {r["name"]: r for r in rep["matched"]}
    assert set(m) == {"簡美雪", "林馥儀", "黃昱森"}
    us = _users(session)
    u = us["簡美雪"]
    assert u.username == "mail:簡美雪" and u.password_hash is None and u.email == "miyuki@corp.test"
    assert u.employee_id == "1001" and u.ad_department == "資訊架構部" and u.email_source == "ad_import"
    assert u.manager_name == "鄭建弘" and u.manager_email == "boss@corp.test"
    # 同名不指派
    assert [a["name"] for a in rep["ambiguous"]] == ["王小明"]
    assert {c["employee_id"] for c in rep["ambiguous"][0]["candidates"]} == {"1004", "1005"}
    assert "王小明" not in us
    # 查無（含沒信箱的、群組名）
    assert {n["name"] for n in rep["notfound"]} == {"張無信", "DBA"}
    assert all(n["note"] == "催辦信轉部門窗口" for n in rep["notfound"])
    assert rep["file"] == "ad.csv" and rep["at"].startswith("2026-10-26")
    assert adimport.last_report(session)["file"] == "ad.csv"


def test_mail_only_account_cannot_login(session):
    _load(session)
    adimport.run_import(session, _base_rows(), "ad.csv", "admin", now=MON)
    assert security.authenticate(session, "mail:簡美雪", "") is None
    assert security.authenticate(session, "mail:簡美雪", "x") is None


def test_existing_user_updated_by_display_name(session):
    _load(session)
    session.add(User(username="u_old", display_name="黃昱森", email="old@corp.test", role=config.ROLE_USER, is_active=True))
    session.commit()
    rep = adimport.run_import(session, _base_rows(), "ad.csv", "admin", now=MON)
    u = session.query(User).filter_by(username="u_old").one()
    assert u.email == "yusen@corp.test" and u.employee_id == "1003"
    assert session.query(User).filter_by(display_name="黃昱森").count() == 1
    assert "更新信箱" in {r["name"]: r for r in rep["matched"]}["黃昱森"]["action"]


def test_manual_email_not_overwritten(client, session):
    _load(session)
    session.add(User(username="u_m", display_name="黃昱森", role=config.ROLE_USER, is_active=True))
    session.commit()
    uid = session.query(User).filter_by(username="u_m").one().id
    assert client.post("/api/users/%d/role" % uid, json={"email": "hand@corp.test"}).status_code == 200
    session.expire_all()
    adimport.run_import(session, _base_rows(), "ad.csv", "admin", now=MON)
    session.expire_all()
    u = session.query(User).filter_by(username="u_m").one()
    assert u.email == "hand@corp.test" and u.email_source == "manual"


def test_mail_change_and_disabled_clears(session):
    _load(session)
    adimport.run_import(session, _base_rows(), "ad.csv", "admin", now=MON)
    rows = _base_rows()
    rows[0]["mail"] = "miyuki.new@corp.test"            # 信箱變了
    rows[1]["Enabled"] = "FALSE"                         # 林馥儀離職（停用）
    rep = adimport.run_import(session, rows, "ad2.csv", "admin", now=MON + dt.timedelta(days=7))
    session.expire_all()
    us = _users(session)
    assert us["簡美雪"].email == "miyuki.new@corp.test"
    assert us["林馥儀"].email is None and "AD 已停用" in us["林馥儀"].email_note
    assert us["林馥儀"].manager_email is None
    d = {x["name"]: x for x in rep["departed"]}
    assert d["林馥儀"]["cleared"] and d["林馥儀"]["old_email"] == "evelyn@corp.test"
    nf = {x["name"]: x for x in rep["notfound"]}
    assert nf["林馥儀"]["note"] == "催辦信轉部門窗口"


def test_missing_from_file_clears_and_partial_file_guard(session):
    _load(session)
    adimport.run_import(session, _base_rows(), "ad.csv", "admin", now=MON)
    rows = [r for r in _base_rows() if r["employeeID"] != "1003"]   # 黃昱森 不在名單
    rep = adimport.run_import(session, rows, "ad2.csv", "admin", now=MON)
    session.expire_all()
    assert _users(session)["黃昱森"].email is None
    assert any(x["name"] == "黃昱森" and x["cleared"] for x in rep["departed"])
    # 部分名單（只剩主管一列）：大量查無 → 不清，只告警
    session.add_all([User(username="x%d" % i, display_name="某%d" % i, email="x%d@corp.test" % i, employee_id="9%03d" % i,
                          email_source="ad_import", role=config.ROLE_USER, is_active=True) for i in range(10)])
    session.commit()
    rep = adimport.run_import(session, [_row("2000", "鄭建弘", "boss@corp.test", mgr="")], "part.csv", "admin", now=MON)
    session.expire_all()
    assert rep["warnings"] and session.query(User).filter_by(username="x1").one().email == "x1@corp.test"


def test_ad_login_user_refreshed_by_username(session):
    _load(session, owners=("黃昱森",))
    session.add(User(username="1005", display_name="王小明 MING", email="old@corp.test", role=config.ROLE_USER, is_active=True))
    session.commit()
    rep = adimport.run_import(session, _base_rows(), "ad.csv", "admin", now=MON)
    session.expire_all()
    u = session.query(User).filter_by(username="1005").one()
    assert u.email == "ming2@corp.test" and u.employee_id == "1005"
    assert any(r["username"] == "1005" for r in rep["refreshed"])


def test_confirm_pick_and_pinned_next_import(client, session):
    _load(session)
    r = client.post("/api/users/ad-import", json={"file_name": "ad.csv", "rows": _base_rows()})
    assert r.status_code == 200
    assert client.post("/api/users/ad-import/confirm", json={"name": "王小明", "employee_id": "9999"}).status_code == 400
    r = client.post("/api/users/ad-import/confirm", json={"name": "王小明", "employee_id": "1005"})
    assert r.status_code == 200
    rep = r.json()["report"]
    assert not rep["ambiguous"] and any(m["name"] == "王小明" and m["employee_id"] == "1005" for m in rep["matched"])
    session.expire_all()
    u = _users(session)["王小明"]
    assert u.email == "ming2@corp.test" and u.manager_email == "boss@corp.test"
    # 再匯入：沿用上次指定
    rep = client.post("/api/users/ad-import", json={"file_name": "ad.csv", "rows": _base_rows()}).json()
    assert not rep["ambiguous"]
    assert {m["name"]: m for m in rep["matched"]}["王小明"]["via"] == "沿用上次指定"
    assert client.get("/api/users/ad-import/last").json()["report"]["file"] == "ad.csv"
    acts = {a.action for a in session.query(AuditLog).all()}
    assert {"ad_import", "ad_import_pick"} <= acts


def test_manager_mapping_ambiguous_and_missing(session):
    _load(session, owners=("簡美雪", "林馥儀", "黃昱森"))
    rows = _base_rows()
    rows[1]["manager"] = "CN=王小明,OU=x,DC=y"       # 主管同名
    rows[2]["manager"] = "CN=不存在,OU=x,DC=y"       # 主管查無
    rep = adimport.run_import(session, rows, "ad.csv", "admin", now=MON)
    mg = {m["name"]: m for m in rep["managers"]}
    assert mg["簡美雪"]["manager_email"] == "boss@corp.test" and mg["簡美雪"]["status"] == "已對上"
    assert mg["林馥儀"]["manager_email"] == "" and "同名" in mg["林馥儀"]["status"]
    assert mg["黃昱森"]["manager_email"] == "" and "查無" in mg["黃昱森"]["status"]
    us = _users(session)
    assert us["林馥儀"].manager_email is None and us["黃昱森"].manager_email is None


def test_phone_ext_never_stored(client, session, engine):
    _load(session)
    rows = [dict(r, Phone="0912-345-678", Ext="分機7788") for r in _base_rows()]
    assert client.post("/api/users/ad-import", json={"file_name": "ad.csv", "rows": rows}).status_code == 200
    engine.dispose()
    blob = open(engine.url.database, "rb").read()
    for p in ("0912-345-678", "分機7788".encode("utf-8")):
        assert (p.encode() if isinstance(p, str) else p) not in blob
    wal = engine.url.database + "-wal"
    import os
    if os.path.exists(wal):
        wb = open(wal, "rb").read()
        assert b"0912-345-678" not in wb and "分機7788".encode("utf-8") not in wb
    rep = client.get("/api/users/ad-import/last").json()["report"]
    assert "Phone" not in str(rep) and "0912" not in str(rep)


def test_super_admin_only(client, engine, monkeypatch):
    f = sessionmaker(bind=engine, expire_on_commit=False, class_=Session)
    with f() as s:
        security.create_user(s, "u1", "pw12345", role="user", display_name="甲")
        security.create_user(s, "d1", "pw12345", role="dept_admin", display_name="乙", department=DEPT)
        security.create_user(s, "s1", "pw12345", role="super_admin", display_name="丙")
    monkeypatch.setattr(config, "NO_AUTH", False)
    body = {"file_name": "ad.csv", "rows": _base_rows()}
    assert client.post("/api/users/ad-import", json=body).status_code == 401
    for u in ("u1", "d1"):
        client.post("/api/logout")
        assert client.post("/api/login", json={"username": u, "password": "pw12345"}).status_code == 200
        assert client.post("/api/users/ad-import", json=body).status_code == 403
        assert client.get("/api/users/ad-import/last").status_code == 403
        assert client.post("/api/users/ad-import/confirm", json={"name": "王小明", "employee_id": "1005"}).status_code == 403
    client.post("/api/logout")
    assert client.post("/api/login", json={"username": "s1", "password": "pw12345"}).status_code == 200
    assert client.post("/api/users/ad-import", json=body).status_code == 200


# ── 升級副本用 AD 主管 ──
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


def _mail_setup(session, esc, test_mode=False):
    appsettings.set_email_config(session, {"enabled": True, "smtp_host": "relay.test", "from_default": "sys@corp.test"})
    session.add(User(username="win", display_name="窗口", email="win@corp.test", department=DEPT,
                     role=config.ROLE_DEPT_ADMIN, is_active=True))
    session.commit()
    kw = {"enabled": True, "departments": [{"department": DEPT, "enabled": True, "cc": "", "escalate_cc": "chief@corp.test",
                                            "send_inventory": False, "send_dunning": True}]}
    if test_mode:
        kw.update(test_mode=True, test_addresses="t1@corp.test")
    automail.save_settings(session, kw, now=MON - dt.timedelta(days=7))
    automail.set_escalate_enabled(session, esc)


def _dun(session):
    return {j["label"]: j for j in automail.preview(session, MON)["jobs"] if j["kind"] == "dunning"}


def test_escalation_uses_ad_manager_when_on(session, smtp):
    _load(session, owners=("簡美雪", "張無信"))
    adimport.run_import(session, _base_rows(), "ad.csv", "admin", now=MON)
    _mail_setup(session, esc=True)
    d = _dun(session)
    assert d["簡美雪"]["to"] == ["miyuki@corp.test"]
    assert d["簡美雪"]["escalate_cc"] == ["boss@corp.test"] and "chief@corp.test" not in d["簡美雪"]["cc"]
    assert d["簡美雪"]["ad_manager"] == {"name": "鄭建弘", "email": "boss@corp.test"}
    # 沒 AD 主管 → 退回部門升級副本
    assert d["張無信"]["ad_manager"] is None and d["張無信"]["escalate_cc"] == ["chief@corp.test"]
    automail.tick(session, MON)
    m = [x for x in smtp if "miyuki@corp.test" in x["env"]][0]
    assert "boss@corp.test" in m["env"] and "chief@corp.test" not in m["env"]


def test_ad_manager_never_mailed_when_switch_off(session, smtp):
    _load(session, owners=("簡美雪",))
    adimport.run_import(session, _base_rows(), "ad.csv", "admin", now=MON)
    _mail_setup(session, esc=False)
    d = _dun(session)["簡美雪"]
    assert d["escalate_cc"] == [] and d["escalate_would_cc"] == ["boss@corp.test"]
    automail.tick(session, MON)
    automail.run_now(session, MON.replace(hour=9), "admin", force=True)
    assert smtp and all("boss@corp.test" not in x["env"] and "boss@corp.test" not in (x["msg"]["Cc"] or "") for x in smtp)


def test_ad_manager_never_mailed_in_test_mode(session, smtp):
    _load(session, owners=("簡美雪",))
    adimport.run_import(session, _base_rows(), "ad.csv", "admin", now=MON)
    _mail_setup(session, esc=True, test_mode=True)
    automail.tick(session, MON)
    automail.test_run(session, MON, "admin", ["t2@corp.test"])
    assert smtp
    for x in smtp:
        assert set(x["env"]) <= {"t1@corp.test", "t2@corp.test"} and not x["msg"].get("Cc")
