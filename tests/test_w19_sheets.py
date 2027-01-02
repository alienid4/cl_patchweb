"""W19：左側工作表清單只出現帳號看得到的工作表（總覽吃 snapshot、下拉吃 /api/sheets）。"""
from sqlalchemy.orm import Session, sessionmaker

from webvuln import config, security
from webvuln.models import RoleGrant

A, B = "資訊架構部", "網路部"


def test_sheet_list_follows_scope(client, engine, monkeypatch):
    rows = [dict(sheet_key=k, plugin_id="p" + k, name="n" + k, host="h" + k, severity="High", owner=o, department=d,
                 close_status="未結案", raw={"Host": "h" + k})
            for k, o, d in (("1-伺服器", "王一", A), ("2-網路", "張三", B), ("3-資料庫", "李二", A))]
    assert client.post("/api/import", json={"source_file": "t.xlsx", "findings": rows}).status_code == 200
    with sessionmaker(bind=engine, expire_on_commit=False, class_=Session)() as s:
        for u, role, name in (("own", "user", "王一"), ("win", "dept_admin", "窗口"), ("mgr", "user", "主管")):
            x = security.create_user(s, u, "pw12345", role=role, display_name=name, department=A)
            if u == "mgr":
                s.add(RoleGrant(user_id=x.id, role="manager", departments=[B], status="active"))
        s.commit()
    monkeypatch.setattr(config, "NO_AUTH", False)
    for who, want in (("own", ["1-伺服器"]), ("win", ["1-伺服器", "3-資料庫"]), ("mgr", ["2-網路"])):
        client.cookies.clear()
        assert client.post("/api/login", json={"username": who, "password": "pw12345"}).status_code == 200
        assert [s["name"] for s in client.get("/api/snapshot").json()["sheets"]] == want
        if who == "own":   # W80：一般使用者沒有總覽
            assert client.get("/api/sheets").status_code == 403
            continue
        assert [s["sheet_key"] for s in client.get("/api/sheets").json()] == want
