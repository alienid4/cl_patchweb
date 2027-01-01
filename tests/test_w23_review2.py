"""W23-F2：第二輪審查。刪帳號會把角色紀錄一起刪掉，AD 登入時「查無紀錄」又被當成可以自動升管理員。"""
from types import SimpleNamespace

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from webvuln import ad, appsettings, config, security
from webvuln.models import RoleGrant, User


def factory(engine):
    return sessionmaker(bind=engine, autoflush=False, expire_on_commit=False, class_=Session)


def _boss(client, engine, monkeypatch, supers):
    with factory(engine)() as s:
        security.create_user(s, "boss", "pw12345", role="super_admin", display_name="管理員")
    monkeypatch.setattr(config, "NO_AUTH", False)
    assert client.post("/api/login", json={"username": "boss", "password": "pw12345"}).status_code == 200
    with factory(engine)() as s:
        appsettings.set_ad_config(s, {"super_admins": supers})
    monkeypatch.setattr(ad, "_bind", lambda c, l, p: (True, SimpleNamespace(unbind=lambda: None), None))
    monkeypatch.setattr(ad, "_lookup_attrs", lambda c, conn, l: {"name": "老王", "department": None, "email": None})


def _ad_login(engine, login):
    with factory(engine)() as s:
        cfg = appsettings.get_ad_config(s)
        u, _ = ad.authenticate_ad_ex(s, cfg, login, "x")
        return u.id, u.role


def test_deleted_admin_cannot_come_back_as_admin(client, engine, monkeypatch):
    _boss(client, engine, monkeypatch, ["E777"])
    uid, role = _ad_login(engine, "E777")
    assert role == "super_admin"
    assert client.post("/api/roles/revoke", json={"user_id": uid, "role": "super_admin"}).status_code == 200
    r = client.delete("/api/users/%d" % uid)
    assert r.status_code == 400 and "請先從清單移除再刪除" in r.json()["detail"]
    assert _ad_login(engine, "E777") == (uid, "user")           # 沒刪成，撤銷紀錄還在
    with factory(engine)() as s:
        assert [g.status for g in s.execute(select(RoleGrant).where(RoleGrant.user_id == uid)).scalars()] == ["revoked"]
        appsettings.set_ad_config(s, {"super_admins": []})       # 從清單移除後才能刪
    assert client.delete("/api/users/%d" % uid).status_code == 200
    assert _ad_login(engine, "E777")[1] == "user"


@pytest.mark.parametrize("username,emp", [("e777", None), ("wang", "E777")])
def test_delete_blocked_by_name_or_employee_id(client, engine, monkeypatch, username, emp):
    _boss(client, engine, monkeypatch, [" E777 "])
    with factory(engine)() as s:
        u = security.create_user(s, username, "pw12345", role="user", display_name="老王")
        u.employee_id = emp
        s.commit()
        uid = u.id
    assert client.delete("/api/users/%d" % uid).status_code == 400


@pytest.mark.parametrize("who,others", [("boss", False), ("other", True)])
def test_local_account_reset_to_window_without_department(client, engine, monkeypatch, who, others):
    """入口盤點時發現：本地帳號改成「沒部門的窗口」不走撤銷 → 最後一位管理員可被降掉，紀錄還是生效中。"""
    _boss(client, engine, monkeypatch, [])
    if others:
        with factory(engine)() as s:
            security.create_user(s, "other", "pw12345", role="super_admin", display_name="另一位")
    r = client.post("/api/users/local", json={"username": who, "password": "pw12345", "role": "dept_admin"})
    assert r.status_code == 400, r.text
    with factory(engine)() as s:
        assert s.execute(select(User.role).where(User.username == who)).scalar_one() == "super_admin"
