"""W18：每筆弱點存負責人員編；同名負責人逐筆分開。"""
import datetime as dt

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from webvuln import config, identity, mailer, security
from webvuln.models import DirectoryEntry, Finding

A = "資訊架構部"


def _people(engine, *specs):
    with sessionmaker(bind=engine, expire_on_commit=False, class_=Session)() as s:
        for emp, name, dept, mail in specs:
            s.add(DirectoryEntry(kind="person", employee_id=emp, chinese_name=name, display_name=name,
                                 department=dept, email=mail, enabled=True))
        s.commit()


def _import(client, *owners):
    rows = [dict(sheet_key="1-s", plugin_id="p%d" % i, name="弱點%d" % i, host="10.1.1.%d" % i, severity="High",
                 owner=o, department=A, remediation_due="2026-07-19", close_status="未結案")
            for i, o in enumerate(owners)]
    assert client.post("/api/import", json={"source_file": "t.xlsx", "findings": rows}).status_code == 200
    return {f["host"]: f["id"] for f in client.get("/api/findings").json()}


def _user(engine, uname, name, emp):
    with sessionmaker(bind=engine, expire_on_commit=False, class_=Session)() as s:
        u = security.create_user(s, uname, "pw12345", role="user", display_name=name, department=A)
        u.employee_id = emp
        s.commit()


def test_unique_name_gets_emp_on_import(client, engine):
    _people(engine, ("E1", "王一", A, "a@x.test"))
    _import(client, "王一", "李二")
    with Session(engine) as s:
        assert {f.owner: f.owner_emp for f in s.execute(select(Finding)).scalars()} == {"王一": "E1", "李二": None}


def test_same_name_split_by_pick(client, engine, monkeypatch):
    _people(engine, ("E1", "王一", A, "a@x.test"), ("E2", "王一", "網路部", "b@x.test"))
    ids = _import(client, "王一", "王一", "王一")
    with Session(engine) as s:
        pick = {e.employee_id: "d:%d" % e.id for e in s.execute(select(DirectoryEntry)).scalars()}
    for host, emp in (("10.1.1.0", "E1"), ("10.1.1.1", "E2")):
        r = client.post("/api/findings/%d/overlay" % ids[host],
                        json={"set_owner": True, "owner": "王一", "owner_pick": pick[emp]})
        assert r.status_code == 200, r.text
    _user(engine, "w1", "王一", "E1")
    _user(engine, "w2", "王一", "E2")
    monkeypatch.setattr(config, "NO_AUTH", False)
    for uname, mine in (("w1", "10.1.1.0"), ("w2", "10.1.1.1")):
        client.cookies.clear()
        assert client.post("/api/login", json={"username": uname, "password": "pw12345"}).status_code == 200
        assert [f["host"] for f in client.get("/api/findings").json()] == [mine]      # 認不出的第三筆兩人都看不到
        other = "10.1.1.1" if mine == "10.1.1.0" else "10.1.1.0"
        for host, code in ((mine, 200), (other, 403), ("10.1.1.2", 403)):
            r = client.post("/api/findings/%d/overlay" % ids[host], json={"set_note": True, "note": "n"})
            assert r.status_code == code, (uname, host, r.text)
    assert "owner_emp" not in client.get("/api/findings").text
    with Session(engine) as s:
        assert mailer.resolve_recipients(s, "王一", A, {}, emp="E2")["to"] == ["b@x.test"]
        assert mailer.resolve_recipients(s, "王一", A, {})["mode"] != "send"        # 不知道是哪位 → 不直寄


def test_reimport_keeps_pick_and_owner_change_drops_it(client, engine):
    _people(engine, ("E1", "王一", A, "a@x.test"), ("E2", "王一", "網路部", "b@x.test"))
    ids = _import(client, "王一")
    with Session(engine) as s:
        e2 = s.execute(select(DirectoryEntry).where(DirectoryEntry.employee_id == "E2")).scalar_one()
    client.post("/api/findings/%d/overlay" % ids["10.1.1.0"], json={"set_owner": True, "owner": "王一",
                                                                   "owner_pick": "d:%d" % e2.id})
    _import(client, "王一")
    with Session(engine) as s:
        f = s.execute(select(Finding).order_by(Finding.id.desc())).scalars().first()
        assert f.owner_emp == "E2"
        f.owner = "李二"
        s.commit()
        assert f.owner_emp is None
        assert identity.refresh(s) == 0
