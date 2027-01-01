"""W23-M-F2：名錄標停用的人不能登入、已登入的立刻失效；部分復原要講明。"""
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from webvuln import ad, appsettings, config, directory, roles
from webvuln.models import AuditLog, DirectoryEntry, RoleGrant, User
from test_w23_review3 import A, account, factory, finding, imp, person, row
from test_w23_merge import world  # noqa: F401
from test_w23_undo_reassign import _demoted_batch, _state, _undo, DENIED

MSG = "名錄顯示你已停用，請找管理員"
EMP = "90000001"


@pytest.fixture
def real(client, monkeypatch):
    monkeypatch.setattr(config, "NO_AUTH", False)
    return client


def _setup(engine, username="leaver", role="user", emp=EMP, pw="pw12345", boss=True):
    with factory(engine)() as s:
        person(s, EMP, "王離職")
        s.commit()
        if boss:
            account(s, "boss", "super_admin")
        account(s, username, role, name="王離職", emp=emp, pw=pw)


def _enable(engine, on, emp=EMP):
    with factory(engine)() as s:
        s.execute(select(DirectoryEntry).where(DirectoryEntry.employee_id == emp)).scalar_one().enabled = on
        s.commit()


def _post(client, who):
    client.cookies.clear()
    return client.post("/api/login", json={"username": who, "password": "pw12345"})


def _fake_ad(monkeypatch, emp=EMP):
    monkeypatch.setattr(appsettings, "get_ad_config", lambda s: {"enabled": True, "base_dn": "dc=x"})
    monkeypatch.setattr(ad, "_bind", lambda c, l, p: (True, SimpleNamespace(unbind=lambda: None), None))
    monkeypatch.setattr(ad, "_lookup_attrs", lambda c, conn, l: {"_matches": 1, "name": "王離職", "employee_id": emp})


def test_local_login_blocked_and_reenabled(real, engine):
    _setup(engine)
    assert _post(real, "leaver").status_code == 200
    _enable(engine, False)
    r = _post(real, "leaver")
    assert r.status_code == 401 and r.json()["detail"] == MSG, r.text
    _enable(engine, True)
    assert _post(real, "leaver").status_code == 200


def test_wrong_password_does_not_reveal_directory_state(real, engine):
    _setup(engine)
    _enable(engine, False)
    r = real.post("/api/login", json={"username": "leaver", "password": "nope"})
    assert r.status_code == 401 and r.json()["detail"] == "密碼錯誤"


def test_old_session_dies_on_next_request_read_and_write(real, engine):
    _setup(engine, role="super_admin")
    assert _post(real, "boss").status_code == 200
    imp(real, [row(1, "王離職")])
    assert _post(real, "leaver").status_code == 200
    fid = finding(engine).id
    note = {"set_note": True, "note": "改備註"}
    assert real.get("/api/findings").status_code == 200
    assert real.post("/api/findings/%d/overlay" % fid, json=note).status_code == 200
    _enable(engine, False)
    assert real.get("/api/findings").status_code == 401
    assert real.post("/api/findings/%d/overlay" % fid, json=note).status_code == 401
    assert real.get("/api/me").json()["authenticated"] is False


@pytest.mark.parametrize("who,emp", [("leaver", EMP), ("adname", None), (EMP, None)])
def test_ad_login_blocked(real, engine, monkeypatch, who, emp):
    """既有 AD 帳號（綁員編）、首次登入（員編只有 AD 給）、帳號就是員編：都擋。"""
    with factory(engine)() as s:
        person(s, EMP, "王離職", enabled=False)
        s.commit()
        account(s, "boss", "super_admin")
        if who == "leaver":
            account(s, who, emp=emp, pw=None)
    _fake_ad(monkeypatch)
    r = _post(real, who)
    assert r.status_code == 401 and r.json()["detail"] == MSG, r.text
    _enable(engine, True)
    assert _post(real, who).status_code == 200


def test_username_as_employee_id_is_blocked(real, engine):
    _setup(engine, username=EMP, emp=None)
    _enable(engine, False)
    assert _post(real, EMP).status_code == 401


@pytest.mark.parametrize("emp", [None, "99999999"])
def test_accounts_not_in_directory_unaffected(real, engine, emp):
    _setup(engine, emp=emp)
    _enable(engine, False)
    assert _post(real, "leaver").status_code == 200
    assert real.get("/api/findings").status_code == 200


def test_last_admin_is_not_blocked_and_flagged(real, engine):
    _setup(engine, role="super_admin", boss=False)
    assert _post(real, "leaver").status_code == 200
    with factory(engine)() as s:
        u = s.execute(select(User)).scalar_one()
        roles.ensure_grants(s)
        s.commit()
    _enable(engine, False)
    with factory(engine)() as s:
        got = roles.check_changes(s)
    assert got and got[0]["suspended"] is False and "請確認" in got[0]["reason"]
    assert _post(real, "leaver").status_code == 200
    assert real.get("/api/roles").status_code == 200
    with factory(engine)() as s:   # 有了另一位可登入的管理員，就照名錄擋
        account(s, "boss", "super_admin")
    assert real.get("/api/roles").status_code == 401
    assert _post(real, "leaver").status_code == 401


def test_disabled_admin_cannot_keep_the_healthy_admin_out(engine):
    """唯一在職的管理員仍算最後一位：停用的本地帳號管理員登不進來，不能拿來頂替。"""
    _setup(engine, role="super_admin")
    _enable(engine, False)
    with factory(engine)() as s:
        users = {u.username: u for u in s.execute(select(User)).scalars()}
        assert roles.is_last_admin(s, users["boss"]) is True
        assert roles.is_last_admin(s, users["leaver"]) is False


# ── 部分復原 ──
@pytest.mark.parametrize("route", ["window", "admin", "paste"])
def test_partial_undo_is_said_out_loud(client, world, route):
    no = _demoted_batch(client, world, route)[0]
    out = _undo(client, no)
    assert (out["reverted"], out["partial_count"], len(out["kept"])) == (0, 1, 1), out
    d = client.get("/api/batch-edits/%d" % no).json()
    assert d["status"] == "部分復原" and d["items"][0]["status"] == "部分復原：" + DENIED, d
    again = _undo(client, no)   # 再按一次：仍是部分復原，不可以說成完全沒復原
    assert again["partial_count"] == 1
    assert client.get("/api/batch-edits/%d" % no).json()["status"] == "部分復原"


def test_full_undo_has_no_partial(client, engine):
    imp(client, [row(1, "李四")])
    r = client.post("/api/findings/bulk-overlay", json={"ids": [finding(engine).id], "set_note": True, "note": "x"})
    no = r.json()["batch_no"]
    out = _undo(client, no)
    assert out["reverted"] == 1 and "partial_count" not in out, out
    assert client.get("/api/batch-edits/%d" % no).json()["status"] == "已復原"


# ── W23-M-F3：AD 名單停用＋AD 綁定成功＝恢復在職（V2.114 #9）；其他停用原因照擋 ──
def _disable(engine, reason, emp=EMP):
    with factory(engine)() as s:
        e = s.execute(select(DirectoryEntry).where(DirectoryEntry.employee_id == emp)).scalar_one()
        e.enabled, e.disabled_reason = False, reason
        s.commit()


def _entry(engine, emp=EMP):
    with factory(engine)() as s:
        return s.execute(select(DirectoryEntry).where(DirectoryEntry.employee_id == emp)).scalar_one()


def _user(engine, username):
    with factory(engine)() as s:
        return s.execute(select(User).where(User.username == username)).scalar_one_or_none()


def test_ad_disabled_login_reenables(real, engine, monkeypatch):
    """取代 F2 的 does_not_reenable：AD 名單比 AD 舊（復職），綁定成功就恢復；停用當下舊 session 照擋。"""
    _setup(engine, username="adname", pw=None)
    _fake_ad(monkeypatch)
    assert _post(real, "adname").status_code == 200
    _disable(engine, "ad_disabled")
    assert real.get("/api/findings").status_code == 401
    r = _post(real, "adname")
    assert r.status_code == 200, r.text
    e = _entry(engine)
    assert (e.enabled, e.disabled_reason) == (True, None)
    assert real.get("/api/findings").status_code == 200
    with factory(engine)() as s:
        got = [a for a in s.query(AuditLog).filter_by(action="directory_login_sync") if "恢復在職" in a.detail]
        assert len(got) == 1 and got[0].ip


@pytest.mark.parametrize("reason,word", [("absent", "名單缺席"), ("manual", "管理者停用")])
def test_ad_login_absent_or_manual_stays_blocked(real, engine, monkeypatch, reason, word):
    """擋下、留「請確認」，而且帳號欄位一個都不改。"""
    _setup(engine, username="adname", pw=None)
    _disable(engine, reason)
    _fake_ad(monkeypatch)
    with factory(engine)() as s:   # 帳號上的舊顯示名，AD 給的不同：被擋就不該被改
        s.execute(select(User).where(User.username == "adname")).scalar_one().display_name = "舊顯示名"
        s.commit()
    before = _user(engine, "adname")
    r = _post(real, "adname")
    assert r.status_code == 401 and r.json()["detail"] == MSG, r.text
    e = _entry(engine)
    assert e.enabled is False and word in (e.login_conflict or "")
    after = _user(engine, "adname")
    assert (after.display_name, after.employee_id) == (before.display_name, before.employee_id)


@pytest.mark.parametrize("reason", ["absent", "manual"])
def test_blocked_ad_first_login_creates_no_account(real, engine, monkeypatch, reason):
    with factory(engine)() as s:
        person(s, EMP, "王離職")
        s.commit()
        account(s, "boss", "super_admin")
    _disable(engine, reason)
    _fake_ad(monkeypatch)
    assert _post(real, "newbie").status_code == 401
    assert _user(engine, "newbie") is None


@pytest.mark.parametrize("attrs", [{"_matches": 1, "name": "王離職", "employee_id": "99999999"},
                                   {"_matches": 2, "name": "王離職", "employee_id": EMP}])
def test_ad_disabled_not_reenabled_when_ad_identity_unsure(real, engine, monkeypatch, attrs):
    """AD 給的員編是別人、或 AD 查到不只一筆：不能拿來恢復在職，照擋。"""
    _setup(engine, username="adname", pw=None)
    _disable(engine, "ad_disabled")
    _fake_ad(monkeypatch)
    monkeypatch.setattr(ad, "_lookup_attrs", lambda c, conn, l: dict(attrs))
    assert _post(real, "adname").status_code == 401
    assert _entry(engine).enabled is False


def test_ad_disabled_reenable_write_failure_blocks(real, engine, monkeypatch):
    """名錄寫不進去就沒恢復在職：照擋（401 不是 500）、記一次失敗。"""
    _setup(engine, username="adname", pw=None)
    _disable(engine, "ad_disabled")
    _fake_ad(monkeypatch)

    def boom(*a, **k):
        raise RuntimeError("x")
    monkeypatch.setattr(directory, "sync_login", boom)
    r = _post(real, "adname")
    assert r.status_code == 401 and r.json()["detail"] == MSG, r.text
    assert _entry(engine).enabled is False
    with factory(engine)() as s:
        assert (appsettings.get_json(s, directory.FAIL_KEY) or {}).get("count") == 1


def test_local_account_ad_disabled_still_blocked(real, engine, monkeypatch):
    _setup(engine)
    _disable(engine, "ad_disabled")
    _fake_ad(monkeypatch)
    r = _post(real, "leaver")
    assert r.status_code == 401 and r.json()["detail"] == MSG, r.text
    assert _entry(engine).enabled is False


def test_last_ad_admin_ad_disabled_login_is_consistent(real, engine, monkeypatch):
    """唯一管理員（AD）被 AD 名單停用：登入後名錄恢復在職，之後多了別位管理員也不會突然被踢。"""
    _setup(engine, username="solo", role="super_admin", pw=None, boss=False)
    _disable(engine, "ad_disabled")
    _fake_ad(monkeypatch)
    assert _post(real, "solo").status_code == 200
    assert _entry(engine).enabled is True
    with factory(engine)() as s:
        account(s, "boss", "super_admin")
    assert real.get("/api/roles").status_code == 200
