"""W23-F3：第三輪審查（Antigravity）7 高 4 中的重現測試。"""
import datetime as dt
import threading
from types import SimpleNamespace

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from webvuln import access, ad, appsettings, changes, config, identity, mailer, roles, security
from webvuln.db import init_db
from webvuln.models import (AuditLog, Case, DirectoryEntry, Finding, ImportBatch, RoleGrant, Transfer,
                            TransferItem, User)

A, B = "資訊架構部", "網路部"


def factory(engine):
    return sessionmaker(bind=engine, autoflush=False, expire_on_commit=False, class_=Session)


def person(s, emp, name, dept=A, enabled=True, source="ad_import", email=None):
    e = DirectoryEntry(kind="person", employee_id=emp, chinese_name=name, display_name=name, department=dept,
                       ad_department=dept, manager_name="老闆", enabled=enabled, source=source, email=email)
    s.add(e)
    return e


def account(s, username, role="user", name=None, dept=A, emp=None, pw="pw12345", grant=False):
    u = security.create_user(s, username, pw or "x12345", role=role, display_name=name or username, department=dept)
    u.employee_id = emp
    if pw is None:
        u.password_hash = None
    s.commit()
    return u


def login(client, who):
    client.cookies.clear()
    assert client.post("/api/login", json={"username": who, "password": "pw12345"}).status_code == 200


def row(i, owner, dept=A, **kw):
    return dict(sheet_key="1-s", plugin_id="p%d" % i, name="弱點%d" % i, host="h%d" % i, severity="High",
                owner=owner, department=dept, remediation_due="2026-07-19", close_status="未結案", **kw)


def imp(client, rows, name="t.xlsx"):
    r = client.post("/api/import", json={"source_file": name, "findings": rows})
    assert r.status_code == 200, r.text


def finding(engine, pid="p1"):
    with factory(engine)() as s:
        return s.execute(select(Finding).join(ImportBatch, ImportBatch.id == Finding.batch_id).where(
            ImportBatch.is_latest.is_(True), Finding.plugin_id == pid)).scalar_one()


# ── H1 ──
def test_departed_admin_does_not_keep_the_seat(engine):
    """兩位 AD 管理員同一次匯入：一位調動、一位離職 → 要留下還能登入的那位。"""
    with factory(engine)() as s:
        appsettings.set_ad_config(s, {"enabled": True})
        person(s, "E1", "甲一")
        person(s, "E2", "乙二")
        s.commit()
        account(s, "E1", "super_admin", emp="E1", pw=None)
        account(s, "E2", "super_admin", emp="E2", pw=None)
        roles.ensure_grants(s)
        s.commit()
        people = {e.employee_id: e for e in s.execute(select(DirectoryEntry)).scalars()}
        people["E1"].department = people["E1"].ad_department = B
        people["E2"].enabled = False
        s.commit()
        roles.check_changes(s)
        left = s.execute(select(User.username).where(User.role == "super_admin")).scalars().all()
    assert left == ["E1"]


def test_mail_only_and_inactive_accounts_are_not_admins(engine):
    with factory(engine)() as s:
        boss = account(s, "boss", "super_admin")
        ghost = account(s, "mail:路人", "super_admin", pw=None)
        off = account(s, "off")
        off.is_active = False
        s.commit()
        assert roles.is_last_admin(s, boss) is True          # 收信帳號不能登入，不算
        assert roles.is_last_admin(s, ghost) is False
        for u in (ghost, off):
            with pytest.raises(ValueError):
                roles.grant(s, "boss", u, "super_admin", None, "A-1", "測試")
            s.rollback()


# ── H2 ──
def _same_name(client, engine, owner_pick_of="E1"):
    with factory(engine)() as s:
        ids = {emp: person(s, emp, "王小明", dep) for emp, dep in (("E1", A), ("E2", B))}
        s.commit()
        ids = {k: v.id for k, v in ids.items()}
        account(s, "boss", "super_admin")
    imp(client, [row(1, "王小明")])
    return ids


def test_transfer_between_same_names_moves_emp_and_undo_restores(client, engine, monkeypatch):
    ids = _same_name(client, engine)
    monkeypatch.setattr(config, "NO_AUTH", False)
    login(client, "boss")
    fid = finding(engine).id
    assert client.post("/api/roles/unresolved/assign", json={"finding_id": fid, "employee_id": "E1"}).status_code == 200
    body = {"ids": [fid], "owner": "王小明", "owner_pick": "d:%d" % ids["E2"], "department": B, "reason": "換人",
            "confirm_same_name": True}
    pre = client.post("/api/transfers/preview", json=body).json()
    r = client.post("/api/transfers", json=dict(body, expect=pre["expect"]))
    assert r.status_code == 200 and r.json()["changed"] == 1, r.text
    assert finding(engine).owner_emp == "E2"
    r = client.post("/api/transfers/%d/undo" % r.json()["transfer_no"])
    assert r.status_code == 200 and r.json()["reverted"] == 1, r.text
    assert finding(engine).owner_emp == "E1"


def test_bulk_edit_undo_restores_emp(client, engine, monkeypatch):
    ids = _same_name(client, engine)
    with factory(engine)() as s:     # W23-F6：批次修改只能換同部門的同名者（跨部門走轉單）
        e = s.execute(select(DirectoryEntry).where(DirectoryEntry.employee_id == "E2")).scalar_one()
        e.department = e.ad_department = A
        s.commit()
    monkeypatch.setattr(config, "NO_AUTH", False)
    login(client, "boss")
    fid = finding(engine).id
    assert client.post("/api/roles/unresolved/assign", json={"finding_id": fid, "employee_id": "E1"}).status_code == 200
    r = client.post("/api/findings/bulk-overlay", json={"ids": [fid], "set_owner": True, "owner": "王小明",
                                                        "owner_pick": "d:%d" % ids["E2"]})
    assert r.status_code == 200 and finding(engine).owner_emp == "E2", r.text
    assert client.post("/api/batch-edits/%d/undo" % r.json()["batch_no"]).status_code == 200
    assert finding(engine).owner_emp == "E1"


# ── H3 ──
def _transfer_record(s, status, emp="E1"):
    f = s.execute(select(Finding)).scalars().first()
    t = Transfer(at=dt.datetime.now(), username="boss", by_name="boss", reason="r", to_owner="王小明",
                 to_department=A, to_employee_id=emp, clear_target=False)
    s.add(t)
    s.flush()
    s.add(TransferItem(transfer_id=t.id, vuln_key="|".join(__import__("webvuln.query").query.vuln_key(f)),
                       host=f.host, name=f.name, import_batch_id=f.batch_id, before={}, after={}, status=status))
    s.commit()


@pytest.mark.parametrize("status", ["applied", "excel", "reverted"])
def test_restart_does_not_overwrite_manual_pick(client, engine, status):
    init_db(engine)     # 先讓列鍵轉換跑完，之後的鍵才跟正式機一樣
    _same_name(client, engine)
    with factory(engine)() as s:
        f = s.execute(select(Finding)).scalar_one()
        identity.pick(s, {"|".join(__import__("webvuln.query").query.vuln_key(f))},
                      SimpleNamespace(employee_id="E2", chinese_name="王小明"))
        s.commit()
        _transfer_record(s, status)
    init_db(engine)
    init_db(engine)
    assert finding(engine).owner_emp == "E2"


@pytest.mark.parametrize("status,want", [("applied", "E1"), ("excel", None), ("reverted", None)])
def test_backfill_runs_once_and_fills_only_blank(client, engine, status, want):
    _same_name(client, engine)
    with factory(engine)() as s:
        _transfer_record(s, status)
        identity.backfill_picks(s)
    assert finding(engine).owner_emp == want
    with factory(engine)() as s:
        for c in s.execute(select(Case)).scalars():
            c.owner_emp = c.owner_emp_for = None
        s.commit()
        identity.backfill_picks(s)
    assert finding(engine).owner_emp is None          # 第二次不再補


# ── H4 ──
def test_name_level_binding_does_not_decide_between_same_names(client, engine):
    with factory(engine)() as s:
        person(s, "E1", "王小明")
        person(s, "E2", "王小明", B)
        u = account(s, "u1", name="王小明", emp="E1")
        u.ad_bound_by = "boss"
        s.commit()
    imp(client, [row(1, "王小明", B)])
    assert finding(engine).owner_emp is None


# ── H5 ──
def _moved_away(client, engine):
    with factory(engine)() as s:
        person(s, "E1", "王一")
        person(s, "E2", "李二")
        s.commit()
        account(s, "u1", name="王一", emp="E1")
        account(s, "win", "dept_admin", name="甲窗口")
        account(s, "boss", "super_admin")
    imp(client, [row(1, "王一")], "a.xlsx")
    old = finding(engine).id
    imp(client, [row(1, "王一")], "b.xlsx")
    return old


@pytest.mark.parametrize("who", ["u1", "win"])
def test_old_batch_ids_cannot_export_rows_moved_to_others(client, engine, monkeypatch, who):
    """W23-F5 後：舊列照當批（套系統換人）歸屬放行。這裡是系統換人，比較畫面也不列給原單位，所以仍 403；
    Excel 改派的已轉出列放行並清空現行欄位，見 test_w23_review5.py。"""
    old = _moved_away(client, engine)
    r = client.post("/api/findings/%d/overlay" % finding(engine).id,
                    json={"set_owner": True, "owner": "李二", "note": "乙部機密備註", "set_note": True})
    assert r.status_code == 200, r.text
    with factory(engine)() as s:     # 換人後部門也歸乙部
        for c in s.execute(select(Case)).scalars():
            c.department_override = B
        s.execute(select(Finding).join(ImportBatch).where(ImportBatch.is_latest.is_(True))).scalar_one().department = B
        s.commit()
    monkeypatch.setattr(config, "NO_AUTH", False)
    login(client, who)
    assert client.post("/api/export/rows", json={"ids": [old]}).status_code == 403
    rows = client.get("/api/compare/rows?side=prev&metric=unresolved").json()
    assert "乙部機密備註" not in str(rows)


def test_compare_overrides_are_per_request(engine):
    """換人對照不能是整個程式共用的一份：別的請求載入時，不能把我這份清掉。"""
    with factory(engine)() as s:
        s.add(Case(vuln_key="1-s|p1|h1", sheet_key="1-s", plugin_id="p1", host="h1", owner_override="李二"))
        s.commit()
        changes._load_ov(s)
    f = Finding(sheet_key="1-s", plugin_id="p1", host="h1", name="n", owner="王一")
    assert changes.eff(f, "owner") == "李二"

    def other():
        with factory(engine)() as s:
            s.query(Case).delete()
            changes._load_ov(s)
            s.rollback()

    t = threading.Thread(target=other)
    t.start()
    t.join(10)
    assert changes.eff(f, "owner") == "李二"


# ── H6／M9 ──
def _fake_ad(monkeypatch, attrs):
    monkeypatch.setattr(ad, "_bind", lambda c, l, p: (True, SimpleNamespace(unbind=lambda: None), None))
    monkeypatch.setattr(ad, "_lookup_attrs", lambda c, conn, l: dict(attrs))


def _ad(engine, login_name, supers=()):
    with factory(engine)() as s:
        u, why = ad.authenticate_ad_ex(s, {"super_admins": list(supers)}, login_name, "x")
        return u, why


def test_ad_login_records_employee_id(engine, monkeypatch):
    with factory(engine)() as s:
        person(s, "E001", "王小明")
        s.commit()
    _fake_ad(monkeypatch, {"_matches": 1, "name": "王小明", "employee_id": "E001"})
    u, _ = _ad(engine, "xmwang")
    assert u.employee_id == "E001"


def test_employee_id_fallback_ignores_case(engine):
    with factory(engine)() as s:
        person(s, "E001", "王小明")
        s.commit()
        assert access.user_emp(s, User(username="e001")) == "E001"


def test_ad_login_case_variants_are_one_account(engine, monkeypatch):
    _fake_ad(monkeypatch, {"name": "老王"})
    u, _ = _ad(engine, "e777", ["E777"])
    assert u.role == "super_admin"                                   # 清單比對也不分大小寫
    with factory(engine)() as s:
        account(s, "boss", "super_admin")
        roles.revoke(s, "boss", s.get(User, u.id), "super_admin")
        s.commit()
    u2, _ = _ad(engine, "E777", ["E777"])
    assert (u2.id, u2.role) == (u.id, "user")                        # 撤銷跟著同一個帳號
    with factory(engine)() as s:
        s.get(User, u.id).is_active = False
        s.commit()
    u3, why = _ad(engine, "E777", ["E777"])
    assert u3 is None and "停用" in why


# ── H7 ──
def _admin_client(client, engine, monkeypatch):
    with factory(engine)() as s:
        account(s, "boss", "super_admin")
    imp(client, [row(1, "甲", A), row(2, "乙", B)])
    monkeypatch.setattr(config, "NO_AUTH", False)
    login(client, "boss")


def _grants(engine, uid):
    with factory(engine)() as s:
        return sorted((g.role, tuple(g.departments or [])) for g in s.execute(select(RoleGrant).where(
            RoleGrant.user_id == uid, RoleGrant.status == "active")).scalars())


@pytest.mark.parametrize("way", ["role", "local"])
def test_demoting_admin_also_drops_window_grant(client, engine, monkeypatch, way):
    _admin_client(client, engine, monkeypatch)
    with factory(engine)() as s:
        uid = account(s, "x").id
    assert client.post("/api/roles/grant", json={"user_id": uid, "role": "dept_admin", "departments": [A]}).status_code == 200
    assert client.post("/api/roles/grant", json={"user_id": uid, "role": "super_admin", "approval_no": "A",
                                                 "reason": "r"}).status_code == 200
    if way == "role":
        r = client.post("/api/users/%d/role" % uid, json={"role": "user"})
    else:
        r = client.post("/api/users/local", json={"username": "x", "password": "pw12345", "role": "user"})
    assert r.status_code == 200, r.text
    assert _grants(engine, uid) == []
    assert client.post("/api/roles/grant", json={"user_id": uid, "role": "manager", "departments": [B]}).status_code == 200
    with factory(engine)() as s:
        assert s.get(User, uid).role == "user"


@pytest.mark.parametrize("way", ["role", "local"])
def test_changing_window_department_goes_through_grant(client, engine, monkeypatch, way):
    _admin_client(client, engine, monkeypatch)
    with factory(engine)() as s:
        ids = [account(s, n, dept=d).id for n, d in (("w1", B), ("w2", B), ("x", A))]
    for i, d in zip(ids, (B, B, A)):
        assert client.post("/api/roles/grant", json={"user_id": i, "role": "dept_admin", "departments": [d]}).status_code == 200

    def move(dept):
        if way == "role":
            return client.post("/api/users/%d/role" % ids[2], json={"department": dept})
        return client.post("/api/users/local", json={"username": "x", "password": "pw12345", "role": "dept_admin",
                                                     "department": dept})

    assert move(B).status_code == 400                     # 乙部已經 2 位
    assert move("").status_code == 400                    # 窗口不能沒有部門
    assert client.post("/api/roles/revoke", json={"user_id": ids[1], "role": "dept_admin"}).status_code == 200
    assert move(B).status_code == 200
    assert _grants(engine, ids[2]) == [("dept_admin", (B,))]


# ── M8 ──
def test_window_activity_hides_admin_actions_and_other_departments(client, engine, monkeypatch):
    with factory(engine)() as s:
        account(s, "boss", "super_admin")
        account(s, "win", "dept_admin")
        account(s, "peer")
    imp(client, [row(1, "甲", A), row(2, "乙", B)])
    from webvuln import cases
    mine, other = ("vuln:" + cases.key_str(finding(engine, p)) for p in ("p1", "p2"))
    with factory(engine)() as s:
        for who, action, target, detail in (
                ("boss", "role_grant", "user:x", "核准單號=SECRET-1"),
                ("boss", "set_overlay", other, "SECRET-2"),
                ("peer", "set_overlay", other, "SECRET-3"),
                ("peer", "set_overlay", mine, "本部門看得到"),
                ("boss", "attach_add", other, "SECRET-4.pdf"),
                ("win", "login", None, "自己的")):
            s.add(AuditLog(username=who, action=action, target=target, detail=detail))
        s.commit()
    monkeypatch.setattr(config, "NO_AUTH", False)
    login(client, "win")
    text = client.get("/api/my-activity").text
    assert "SECRET" not in text and "本部門看得到" in text and "自己的" in text


# ── M10 ──
def test_plain_user_cannot_reassign(client, engine, monkeypatch):
    with factory(engine)() as s:
        account(s, "u1", name="王一")
    imp(client, [row(1, "王一")])
    fid = finding(engine).id
    monkeypatch.setattr(config, "NO_AUTH", False)
    login(client, "u1")
    url = "/api/findings/%d/overlay" % fid
    assert client.post(url, json={"set_owner": True, "owner": "李二"}).status_code == 403
    assert client.post(url, json={"set_department": True, "department": B}).status_code in (400, 403)
    r = client.post("/api/findings/bulk-overlay", json={"ids": [fid], "set_owner": True, "owner": "李二"})
    assert r.status_code == 200 and r.json()["changed"] == 0
    body = {"ids": [fid], "owner": "李二", "department": A, "reason": "r"}
    assert client.post("/api/transfers/preview", json=body).status_code == 403
    assert client.post("/api/transfers", json=dict(body, expect={})).status_code == 403
    assert finding(engine).owner == "王一"
    assert client.post(url, json={"set_owner": True, "owner": "王一", "set_note": True, "note": "處理中"}).status_code == 200


# ── M11 ──
def test_weekly_only_to_admin_or_window(client, engine, monkeypatch):
    with factory(engine)() as s:
        for n, role in (("plain", "user"), ("win", "dept_admin")):
            u = account(s, n, role)
            u.email, u.weekly_report = n + "@x.tw", True
        s.commit()
    sent = []
    monkeypatch.setattr(mailer.smtplib, "SMTP", lambda *a, **k: SimpleNamespace(
        sendmail=lambda f, to, m: sent.extend(to), quit=lambda: None, starttls=lambda: None,
        noop=lambda: (250, b"OK")))
    cfg = {"enabled": True, "smtp_host": "x", "from_default": "a@x.tw"}
    with factory(engine)() as s:
        mailer.send_weekly(s, cfg)
    assert sent == ["win@x.tw"]


def test_losing_window_role_turns_weekly_off(engine):
    with factory(engine)() as s:
        account(s, "boss", "super_admin")
        u = account(s, "win", "dept_admin")
        u.weekly_report = True
        s.commit()
        roles.revoke(s, "boss", u, "dept_admin")
        s.commit()
        assert s.get(User, u.id).weekly_report is False
        old = account(s, "plain")
        old.weekly_report = True          # 升版前自己開過的一般使用者
        s.commit()
        uid = old.id
    init_db(engine)
    with factory(engine)() as s:
        assert s.get(User, uid).weekly_report is False
