"""W23-3 角色指派：核准單號、最後一位管理員、窗口上限、名錄異動暫停、清單匯出、稽核紀錄不可改刪。"""
import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import DatabaseError
from sqlalchemy.orm import Session, sessionmaker

from webvuln import config, db as dbmod, roles, security
from webvuln.models import DirectoryEntry, RoleGrant, User

A, B = "資訊架構部", "網路部"
OK = {"approval_no": "A-1", "reason": "測試"}


def make(engine, uname, role="user", dept=A, name=None, emp=None):
    with sessionmaker(bind=engine, expire_on_commit=False, class_=Session)() as s:
        u = security.create_user(s, uname, "pw12345", role=role, display_name=name or uname, department=dept)
        if emp:
            u.employee_id = emp
            s.commit()
        return u.id


def login(client, who):
    client.cookies.clear()
    assert client.post("/api/login", json={"username": who, "password": "pw12345"}).status_code == 200


@pytest.fixture
def admin(client, engine, monkeypatch):
    uid = make(engine, "boss", "super_admin")
    monkeypatch.setattr(config, "NO_AUTH", False)
    login(client, "boss")
    return uid


def grant(client, uid, role, **kw):
    return client.post("/api/roles/grant", json=dict(user_id=uid, role=role, **kw))


def test_admin_and_company_need_approval(client, engine, admin):
    uid = make(engine, "u1")
    for role in ("super_admin", "company_ro"):
        assert grant(client, uid, role).status_code == 400
        assert grant(client, uid, role, approval_no="A-1").status_code == 400
    assert client.post("/api/users/%d/role" % uid, json={"role": "super_admin"}).status_code == 400
    assert client.post("/api/users/local", json={"username": "s9", "password": "pw12345",
                                                 "role": "super_admin"}).status_code == 400
    assert grant(client, uid, "company_ro", **OK).status_code == 200
    login(client, "u1")
    assert client.get("/api/me").json()["roles"] == ["R2"]
    assert grant(client, uid, "super_admin", **OK).status_code == 403


def test_last_admin_cannot_be_removed(client, engine, admin):
    for r in (client.post("/api/roles/revoke", json={"user_id": admin, "role": "super_admin"}),
              client.post("/api/users/%d/role" % admin, json={"role": "user"}),
              client.post("/api/users/%d/role" % admin, json={"is_active": False}),
              client.post("/api/users/local", json={"username": "boss", "password": "pw12345", "role": "user"}),
              client.delete("/api/users/%d" % admin)):
        assert r.status_code == 400, r.text
    second = make(engine, "boss2")
    assert grant(client, second, "super_admin", **OK).status_code == 200
    assert client.post("/api/roles/revoke", json={"user_id": admin, "role": "super_admin"}).status_code == 200
    assert client.get("/api/roles").status_code == 403


def test_window_cap_and_department_required(client, engine, admin):
    ids = [make(engine, "w%d" % i) for i in range(3)]
    assert grant(client, ids[0], "dept_admin").status_code == 200
    assert grant(client, ids[1], "dept_admin").status_code == 200
    r = grant(client, ids[2], "dept_admin")
    assert r.status_code == 400 and "上限" in r.json()["detail"]
    assert grant(client, ids[2], "manager").status_code == 400
    assert grant(client, ids[2], "manager", departments=["不存在部"]).status_code == 400
    assert grant(client, ids[2], "manager", departments=[A]).status_code == 200
    login(client, "w2")
    me = client.get("/api/me").json()
    assert me["home"] == "report" and me["can_write"] is False and me["read_departments"] == [A]


def test_directory_change_suspends_and_reconfirm(client, engine, admin):
    uid = make(engine, "m1", emp="E9", name="張三")
    with Session(engine) as s:
        s.add(DirectoryEntry(kind="person", employee_id="E9", chinese_name="張三", display_name="張三",
                             department=A, ad_department=A, manager_name="李四", enabled=True))
        s.commit()
    assert grant(client, uid, "manager", departments=[A]).status_code == 200
    with Session(engine) as s:
        e = s.execute(select(DirectoryEntry).where(DirectoryEntry.employee_id == "E9")).scalar_one()
        e.ad_department = e.department = B
        s.commit()
        out = roles.check_changes(s)
    assert [(x["username"], x["suspended"]) for x in out] == [("m1", True)]
    assert client.get("/api/me").json()["role_alerts"] == 1
    login(client, "m1")
    assert client.get("/api/me").json()["roles"] == ["R5"]
    login(client, "boss")
    g = [x for x in client.get("/api/roles").json()["grants"] if x["username"] == "m1"][0]
    assert g["status"] == "suspended" and "部門異動" in g["suspend_reason"]
    assert client.post("/api/roles/reconfirm", json={"grant_id": g["grant_id"]}).status_code == 200
    login(client, "m1")
    assert client.get("/api/me").json()["roles"] == ["R3"]


def test_export_list_and_suggestions(client, engine, admin):
    with Session(engine) as s:
        for emp, name, mgr in (("E1", "主管甲", ""), ("E2", "部屬乙", "主管甲")):
            s.add(DirectoryEntry(kind="person", employee_id=emp, chinese_name=name, display_name=name,
                                 department=A, manager_name=mgr, enabled=True))
        s.commit()
    r = client.get("/api/roles/export")
    assert r.status_code == 200 and r.content[:2] == b"PK"
    assert [x["name"] for x in client.get("/api/roles").json()["suggestions"]] == ["主管甲"]
    acts = [i["action"] for i in client.get("/api/my-activity").json()["items"]]
    assert "role_export" in acts


def test_audit_log_append_only(client, engine, admin):
    dbmod._lock_audit_log(engine)
    for sql in ("UPDATE audit_log SET detail='x'", "DELETE FROM audit_log"):
        with pytest.raises(DatabaseError):
            with engine.begin() as conn:
                conn.execute(text(sql))


def test_ad_super_list_does_not_restore_revoked(client, engine, admin):
    uid = make(engine, "boss2")
    assert grant(client, uid, "super_admin", **OK).status_code == 200
    assert client.post("/api/roles/revoke", json={"user_id": uid, "role": "super_admin"}).status_code == 200
    with Session(engine) as s:
        assert s.get(User, uid).role == "user"
        assert [g.status for g in s.execute(select(RoleGrant).where(RoleGrant.user_id == uid)).scalars()] == ["revoked"]
