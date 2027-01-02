"""W23-F1：獨立審查 R1 的高、中風險與規格差異。"""
import re
import threading

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event, inspect, select
from sqlalchemy.orm import Session, sessionmaker

from webvuln import config, identity, roles, security, seedtest
from webvuln import main as m
from webvuln.db import init_db
from webvuln.models import AuditLog, Case, DirectoryEntry, Finding, RoleGrant, User

A = "資訊架構部"
OK = {"approval_no": "A-1", "reason": "測試"}
WRITES = re.compile(r"^\s*(UPDATE|DELETE FROM|INSERT INTO)\s+(app_user|role_grant|case_overlay)\b", re.I)


def factory(engine):   # 跟正式 SessionLocal 一樣
    return sessionmaker(bind=engine, autoflush=False, expire_on_commit=False, class_=Session)


def person(s, emp, name, dept=A, mgr="老闆"):
    s.add(DirectoryEntry(kind="person", employee_id=emp, chinese_name=name, display_name=name, department=dept,
                         ad_department=dept, manager_name=mgr, enabled=True, source="manual"))


def make_admins(engine, names=("a1", "a2"), directory=False):
    ids = {}
    with factory(engine)() as s:
        for i, u in enumerate(names):
            x = security.create_user(s, u, "pw12345", role="super_admin", display_name=u, department=A)
            ids[u] = x.id
            if directory:
                x.employee_id = "E%d" % i
                person(s, "E%d" % i, u)
        s.commit()
        roles.ensure_grants(s)
        s.commit()
    return ids


def admins_left(engine):
    with factory(engine)() as s:
        return list(s.execute(select(User.username).where(User.role == "super_admin",
                                                          User.is_active.is_(True))).scalars())


def test_two_admins_not_both_suspended(engine):
    """H1：部門改名讓兩位管理員同時異動 → 至少留一位。"""
    make_admins(engine, directory=True)
    with factory(engine)() as s:
        for e in s.execute(select(DirectoryEntry)).scalars():
            e.department = e.ad_department = "資訊架構處"
        s.commit()
        out = roles.check_changes(s)
    assert [x["suspended"] for x in out] == [True, False]
    assert len(admins_left(engine)) == 1


class Meet:
    """兩個執行緒都做完檢查、要寫第一筆之前先碰面（各只碰一次；對方被鎖擋住時 1 秒後放行）。"""

    def __init__(self, engine):
        self.bar, self.seen, self.engine = threading.Barrier(2), threading.local(), engine

    def __call__(self, conn, cursor, statement, params, context, executemany):
        if not getattr(self.seen, "done", False) and WRITES.match(statement):   # 網頁請求跑在伺服器自己的執行緒，不能用執行緒名稱分
            self.seen.done = True
            try:
                self.bar.wait(timeout=1)
            except threading.BrokenBarrierError:
                pass

    def run(self, *jobs):
        out = [None] * len(jobs)

        def go(i, job):
            try:
                out[i] = job()
            except Exception as e:  # noqa: BLE001
                out[i] = repr(e)

        event.listen(self.engine, "before_cursor_execute", self)
        try:
            ts = [threading.Thread(target=go, args=(i, j)) for i, j in enumerate(jobs)]
            [t.start() for t in ts]
            [t.join(30) for t in ts]
        finally:
            event.remove(self.engine, "before_cursor_execute", self)
        return out


def _reduce(kind, c, target, uid):
    if kind == "revoke":
        return lambda: c.post("/api/roles/revoke", json={"user_id": uid, "role": "super_admin"}).status_code
    if kind == "demote":
        return lambda: c.post("/api/users/%d/role" % uid, json={"role": "user"}).status_code
    if kind == "disable":
        return lambda: c.post("/api/users/%d/role" % uid, json={"is_active": False}).status_code
    if kind == "delete":
        return lambda: c.delete("/api/users/%d" % uid).status_code
    return lambda: c.post("/api/users/local", json={"username": target, "password": "pw12345",
                                                    "role": "user"}).status_code


KINDS = ("revoke", "demote", "disable", "delete", "local")


@pytest.mark.parametrize("kind", KINDS)
def test_admins_removing_each_other_at_once(client, engine, monkeypatch, kind):
    """H2：所有會讓管理員變少的入口，兩位同時互砍，至少剩一位。"""
    ids = make_admins(engine)
    monkeypatch.setattr(config, "NO_AUTH", False)
    other = TestClient(m.app)
    for c, who in ((client, "a1"), (other, "a2")):
        assert c.post("/api/login", json={"username": who, "password": "pw12345"}).status_code == 200
    out = Meet(engine).run(_reduce(kind, client, "a2", ids["a2"]), _reduce(kind, other, "a1", ids["a1"]))
    assert len(admins_left(engine)) >= 1, (kind, out)
    assert sorted(out)[0] == 200, out


def test_directory_suspend_racing_revoke(engine):
    """H2：名錄異動暫停（a1）跟手動撤銷（a2）同時進行，至少剩一位。"""
    ids = make_admins(engine, directory=True)
    with factory(engine)() as s:
        e = s.execute(select(DirectoryEntry).where(DirectoryEntry.employee_id == "E0")).scalar_one()
        e.department = e.ad_department = "別處"
        s.commit()

    def check():
        with factory(engine)() as s:
            return roles.check_changes(s)

    def revoke():
        with factory(engine)() as s:
            roles.revoke(s, "a1", s.get(User, ids["a2"]), "super_admin")
            s.commit()

    out = Meet(engine).run(check, revoke)
    assert len(admins_left(engine)) >= 1, out


def test_seedtest_reset_keeps_last_admin(engine, monkeypatch):
    """H2 盤點：指令列重設測試帳號不能把最後一位管理員降級。"""
    with factory(engine)() as s:
        security.create_user(s, "admin", "pw12345", role="super_admin", display_name="真的管理員")
    monkeypatch.setattr(seedtest, "SessionLocal", factory(engine))
    monkeypatch.setattr(seedtest, "init_db", lambda: None)
    monkeypatch.setattr(seedtest, "_password", lambda: "pw123456")
    monkeypatch.setattr(seedtest, "ACCOUNTS", [("admin", "本地部門窗口", "dept_admin")])
    monkeypatch.setattr("sys.argv", ["seedtest", "--reset"])
    assert seedtest.main() == 0
    assert admins_left(engine) == ["admin"]


def _same_name(client, engine):
    """同名兩位（E1、E2），一列弱點認不出是誰。回 finding id。"""
    with factory(engine)() as s:
        person(s, "E1", "王小明")
        person(s, "E2", "王小明", "網路部")
        for u, emp in (("u1", "E1"), ("u2", "E2")):
            x = security.create_user(s, u, "pw12345", role="user", display_name="王小明", department=A)
            x.employee_id = emp
        security.create_user(s, "boss", "pw12345", role="super_admin", display_name="管理員")
        s.commit()
    row = dict(sheet_key="1-s", plugin_id="p1", name="弱點1", host="h1", severity="High", owner="王小明",
               department=A, remediation_due="2026-07-19", close_status="未結案",
               raw={"Host": "h1", "Port": 443})
    assert client.post("/api/import", json={"source_file": "t.xlsx", "findings": [row]}).status_code == 200
    return client.get("/api/findings").json()[0]["id"]


def _as(client, who):
    client.cookies.clear()
    assert client.post("/api/login", json={"username": who, "password": "pw12345"}).status_code == 200


def _rows(client):
    return sum(len(x["rows"]) for x in client.get("/api/snapshot").json()["sheets"])


def test_snapshot_follows_rebinding(client, engine, monkeypatch):
    """M1：改綁到另一位同名者後，原本那位的快照（含瀏覽器快取指紋）要跟著變。"""
    fid = _same_name(client, engine)
    monkeypatch.setattr(config, "NO_AUTH", False)

    def assign(emp):
        _as(client, "boss")
        assert client.post("/api/roles/unresolved/assign",
                           json={"finding_id": fid, "employee_id": emp}).status_code == 200
        _as(client, "u1")
        return _rows(client), client.get("/api/snapshot-meta").json()["ov_sig"]

    n1, sig1 = assign("E1")
    n2, sig2 = assign("E2")
    assert (n1, n2) == (1, 0) and sig1 != sig2


def test_unresolved_list_assign_and_todo(client, engine, monkeypatch):
    """M2：認不出的列，管理員清單看得到、指定後本人看得到；首頁件數跟著減少。"""
    fid = _same_name(client, engine)
    monkeypatch.setattr(config, "NO_AUTH", False)
    _as(client, "u2")
    assert _rows(client) == 0
    assert client.get("/api/roles/unresolved").status_code == 403
    assert client.post("/api/roles/unresolved/assign", json={"finding_id": fid, "employee_id": "E2"}).status_code == 403
    assert "todo" not in client.get("/api/me").json() or client.get("/api/me").json()["todo"] is None
    _as(client, "boss")
    items = client.get("/api/roles/unresolved").json()["items"]
    assert [(x["finding_id"], x["owner"], sorted(c["employee_id"] for c in x["candidates"])) for x in items] \
        == [(fid, "王小明", ["E1", "E2"])]
    assert client.get("/api/me").json()["todo"] == {"roles": 0, "unresolved": 1}
    bad = client.post("/api/roles/unresolved/assign", json={"finding_id": fid, "employee_id": "E9"})
    assert bad.status_code == 400
    assert client.post("/api/roles/unresolved/assign", json={"finding_id": fid, "employee_id": "E2"}).status_code == 200
    assert client.get("/api/roles/unresolved").json()["items"] == []
    assert client.get("/api/me").json()["todo"] == {"roles": 0, "unresolved": 0}
    with factory(engine)() as s:
        assert s.execute(select(AuditLog).where(AuditLog.action == "owner_emp_assign")).scalar_one().username == "boss"
    _as(client, "u2")
    assert _rows(client) == 1


def test_dept_query_has_port(client, engine, monkeypatch):
    _same_name(client, engine)
    monkeypatch.setattr(config, "NO_AUTH", False)
    with factory(engine)() as s:
        security.create_user(s, "qwin", "pw12345", role="dept_admin", display_name="查詢窗口", department=A)
    _as(client, "qwin")
    item = client.get("/api/dept-query?q=h1").json()["items"][0]
    assert (item["host"], item["port"]) == ("h1", "443")


def test_window_home_is_case_work(client, engine, monkeypatch):
    with factory(engine)() as s:
        security.create_user(s, "win", "pw12345", role="dept_admin", display_name="窗口", department=A)
    monkeypatch.setattr(config, "NO_AUTH", False)
    _as(client, "win")
    assert client.get("/api/me").json()["home"] == "work"


def test_owner_emp_index_on_upgraded_db(engine):
    """M3：舊庫升版（只補欄）也要有 finding.owner_emp 的索引，跟新庫一致。"""
    with engine.begin() as c:
        c.exec_driver_sql("DROP INDEX ix_finding_owner_emp")
    init_db(engine)
    assert "ix_finding_owner_emp" in {i["name"] for i in inspect(engine).get_indexes("finding")}
