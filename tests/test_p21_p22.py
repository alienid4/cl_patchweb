"""P21：名錄匯入「預覽」完全不寫資料庫。P22：名錄停用擋登入的三個低風險（不留帳號異動／最後管理員／請確認）。"""
from types import SimpleNamespace

import pytest
from sqlalchemy import select, text

from webvuln import ad, appsettings, config, directory, roles
from webvuln.models import AuditLog, DirectoryEntry, RoleGrant, User
from test_v2111_ad_import import _post, _row
from test_w23_review3 import account, factory, person

EMP = "90000001"


@pytest.fixture
def real(client, monkeypatch):
    monkeypatch.setattr(config, "NO_AUTH", False)
    return client


def _dump(engine):
    with engine.connect() as c:
        names = [n for (n,) in c.execute(text("select name from sqlite_master where type='table' order by name"))]
        return {n: sorted(repr(tuple(r)) for r in c.execute(text('select * from "%s"' % n))) for n in names}


# ── P21 ──
def _window(engine, enabled=True):
    """一位部門窗口（名錄有快照）＋另一位最高管理員。"""
    with factory(engine)() as s:
        e = person(s, EMP, "王窗口", email="w@corp.test", enabled=enabled)
        e.disabled_reason = None if enabled else directory.DIS_AD
        e.manager_name = None   # 匯入列沒有主管檔案列時名錄主管是空的，不要混進「主管異動」
        s.commit()
        account(s, "boss", "super_admin")
        account(s, "win", "admin", name="王窗口", emp=EMP)
        roles.ensure_grants(s)
        s.commit()


def _rows(dept="網路部"):
    return [_row(EMP, "王窗口", "w@corp.test", dept=dept, mgr="CN=老闆,OU=x,DC=corp")]


def _win(engine):
    with factory(engine)() as s:
        u = s.execute(select(User).where(User.username == "win")).scalar_one()
        return u.role, sorted(g.status for g in s.execute(select(RoleGrant).where(RoleGrant.user_id == u.id)).scalars())


def test_preview_writes_nothing_and_lists_suspension_then_apply_once(client, engine):
    _window(engine)
    before = _dump(engine)
    r = _post(client, _rows())
    assert r.status_code == 200, r.text
    assert _dump(engine) == before
    assert [(x["username"], x["change"]) for x in r.json()["role_changes"]] == [("win", "suspend")]
    r2 = _post(client, _rows(), apply=True, token=r.json()["token"])
    assert r2.status_code == 200, r2.text
    assert _win(engine) == ("user", ["suspended"])


def test_preview_writes_nothing_when_role_change_already_pending(client, engine):
    """221 的情形：名錄早已變了、角色還沒暫停——按預覽不能順手暫停，套用要一次成功。"""
    _window(engine)
    with factory(engine)() as s:
        e = s.execute(select(DirectoryEntry)).scalar_one()
        e.department = e.ad_department = "網路部"
        s.commit()
    before = _dump(engine)
    r = _post(client, _rows())
    assert r.status_code == 200, r.text
    assert _dump(engine) == before
    assert [(x["username"], x["change"]) for x in r.json()["role_changes"]] == [("win", "suspend")]
    r2 = _post(client, _rows(), apply=True, token=r.json()["token"])
    assert r2.status_code == 200, r2.text


def test_apply_succeeds_once_right_after_preview(client, engine):
    _window(engine)
    with factory(engine)() as s:
        e = s.execute(select(DirectoryEntry)).scalar_one()
        e.department = e.ad_department = "網路部"
        s.commit()
    r = _post(client, _rows())
    r2 = _post(client, _rows(), apply=True, token=r.json()["token"])
    assert r2.status_code == 200, r2.text
    assert _win(engine) == ("user", ["suspended"])


def test_preview_lists_login_restore(client, engine):
    _window(engine, enabled=False)
    before = _dump(engine)
    r = _post(client, _rows(dept="資訊架構部"))
    assert r.status_code == 200, r.text
    assert _dump(engine) == before
    assert [(x["username"], x["change"]) for x in r.json()["role_changes"]] == [("win", "restore")]


# ── P22 ──
def _fake_ad(monkeypatch, emp=EMP, name="王回任", dept="資訊處", matches=1, supers=()):
    monkeypatch.setattr(appsettings, "get_ad_config",
                        lambda s: {"enabled": True, "base_dn": "dc=x", "super_admins": list(supers)})
    monkeypatch.setattr(ad, "_bind", lambda c, l, p: (True, SimpleNamespace(unbind=lambda: None), None))
    monkeypatch.setattr(ad, "_lookup_attrs", lambda c, conn, l: {"_matches": matches, "name": name,
                                                                 "employee_id": emp, "department": dept})


def _disabled(engine, boss=True):
    with factory(engine)() as s:
        e = person(s, EMP, "王回任", enabled=False)
        e.disabled_reason = directory.DIS_AD
        s.commit()
        if boss:
            account(s, "boss", "super_admin")


def _login(client, who):
    client.cookies.clear()
    return client.post("/api/login", json={"username": who, "password": "x"})


def _user(engine, name):
    with factory(engine)() as s:
        return s.execute(select(User).where(User.username == name)).scalar_one_or_none()


def _entry(engine):
    with factory(engine)() as s:
        return s.execute(select(DirectoryEntry).where(DirectoryEntry.employee_id == EMP)).scalar_one()


def _audits(engine):
    with factory(engine)() as s:
        return [a.detail or "" for a in s.execute(select(AuditLog).where(
            AuditLog.action == "directory_login_sync")).scalars()]


def test_l1_blocked_first_login_creates_no_account(real, engine, monkeypatch):
    _disabled(engine)
    _fake_ad(monkeypatch, name="John Wang")
    assert _login(real, "newbie").status_code == 401
    assert _user(engine, "newbie") is None


def test_l1_blocked_existing_account_unchanged(real, engine, monkeypatch):
    _disabled(engine)
    with factory(engine)() as s:
        account(s, "adname", "user", name="舊顯示名", emp=EMP, pw=None)
    _fake_ad(monkeypatch, name="John Wang")
    assert _login(real, "adname").status_code == 401
    u = _user(engine, "adname")
    assert (u.display_name, u.ad_department, u.department) == ("舊顯示名", None, "資訊架構部")


@pytest.mark.parametrize("kw,want", [
    ({"name": "John Wang"}, "AD 顯示名不是中文"),
    ({"matches": 2}, "AD 查到 2 筆"),
    ({"emp": "90000002"}, "員編跟名錄不符"),
])
def test_l3_reason_noted_when_not_restored(real, engine, monkeypatch, kw, want):
    _disabled(engine)
    with factory(engine)() as s:
        account(s, "adname", "user", name="王回任", emp=EMP, pw=None)
    _fake_ad(monkeypatch, **kw)
    assert _login(real, "adname").status_code == 401
    e = _entry(engine)
    assert e.enabled is False and e.disabled_reason == directory.DIS_AD
    assert want in (e.login_conflict or "") and "未自動恢復" in e.login_conflict and "請確認" in e.login_conflict
    assert any(want in d and "未自動恢復" in d for d in _audits(engine)), _audits(engine)


def _solo(engine):
    _disabled(engine, boss=False)
    with factory(engine)() as s:
        account(s, "solo", "super_admin", emp=EMP, pw=None)


def test_l2_last_admin_admitted_when_directory_write_raises(real, engine, monkeypatch):
    _solo(engine)
    _fake_ad(monkeypatch)

    def boom(*a, **k):
        raise RuntimeError("寫入失敗")

    monkeypatch.setattr(directory, "sync_login", boom)
    r = _login(real, "solo")
    assert r.status_code == 200, r.text
    assert real.get("/api/findings").status_code == 200
    assert "請確認" in (_entry(engine).login_conflict or "")


def _lock_directory(engine):
    with engine.begin() as c:
        for op in ("INSERT", "UPDATE"):
            c.exec_driver_sql("create trigger t_no_%s before %s on directory_person "
                              "begin select raise(abort, 'no write'); end" % (op.lower(), op))


def test_l2_last_admin_admitted_even_if_note_cannot_be_written(real, engine, monkeypatch):
    _solo(engine)
    _fake_ad(monkeypatch)
    _lock_directory(engine)
    r = _login(real, "solo")
    assert r.status_code == 200, r.text
    assert real.get("/api/findings").status_code == 200


def test_l2_first_login_super_admin_with_no_other_admin(real, engine, monkeypatch):
    _disabled(engine, boss=False)
    _fake_ad(monkeypatch, supers=["root1"])
    _lock_directory(engine)
    r = _login(real, "root1")
    assert r.status_code == 200, r.text
    assert _user(engine, "root1").role == "super_admin"


def test_l2_not_last_admin_still_blocked_when_write_fails(real, engine, monkeypatch):
    _disabled(engine)
    with factory(engine)() as s:
        account(s, "second", "super_admin", emp=EMP, pw=None)
    _fake_ad(monkeypatch)
    _lock_directory(engine)
    assert _login(real, "second").status_code == 401


@pytest.mark.parametrize("role", ["user", "super_admin"])
def test_l2_unbound_account_still_blocked_when_write_fails(real, engine, monkeypatch, role):
    """帳號原本沒綁員編（這次登入才綁）：名錄寫入失敗的回退不能把員編弄丟而放行。"""
    _disabled(engine)
    with factory(engine)() as s:
        account(s, "second", role, pw=None)
    _fake_ad(monkeypatch)
    _lock_directory(engine)
    assert _login(real, "second").status_code == 401
    assert real.get("/api/findings").status_code == 401
