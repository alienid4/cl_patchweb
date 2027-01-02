"""W23 根因：同仁以為「承辦作業只有最高管理員看得到」。
兩條資料路徑的範圍不一樣：總覽吃 /api/snapshot（完全沒過濾、連未登入都拿得到），
承辦作業吃 /api/report（一般使用者只看「顯示名一字不差＝負責人」的列，AD 顯示名帶英文名就一筆都沒有）。"""
from sqlalchemy.orm import Session, sessionmaker

from webvuln import config, security


def seed(client, engine):
    fs = [dict(sheet_key="1-s", plugin_id=str(100 + i), name=f"弱點{i}", host=f"10.30.5.{i}",
               severity="High", department="資訊架構部", owner="段譽" if i < 2 else "喬峰",
               remediation_due="2026-07-19", close_status="未結案",
               raw={"負責人": "段譽" if i < 2 else "喬峰", "Solution": "SECRET-%d" % i}) for i in range(4)]
    assert client.post("/api/import", json={"source_file": "t.xlsx", "findings": fs}).status_code == 200
    with sessionmaker(bind=engine, expire_on_commit=False, class_=Session)() as s:
        security.create_user(s, "u1", "pw12345", role="user", display_name="段譽 DUAN",
                             department="資訊架構部")


def login(client, u="u1"):
    client.post("/api/logout")
    assert client.post("/api/login", json={"username": u, "password": "pw12345"}).status_code == 200


def test_work_pages_show_own_rows_with_english_name_suffix(client, engine, monkeypatch):
    seed(client, engine)
    monkeypatch.setattr(config, "NO_AUTH", False)
    login(client)
    assert len(client.get("/api/findings").json()) == 2   # 修前 0：承辦作業整個是空的


def test_snapshot_follows_same_scope(client, engine, monkeypatch):
    seed(client, engine)
    monkeypatch.setattr(config, "NO_AUTH", False)
    login(client)
    rows = [r for sh in client.get("/api/snapshot").json()["sheets"] for r in sh["rows"]]
    assert {r["負責人"] for r in rows} == {"段譽"}   # 修前連喬峰的列與 Solution 都下載得到


def test_anonymous_cannot_read(client, engine, monkeypatch):
    seed(client, engine)
    monkeypatch.setattr(config, "NO_AUTH", False)
    client.post("/api/logout")
    for url in ("/api/snapshot", "/api/findings", "/api/report", "/api/export", "/api/cases", "/api/owners"):
        assert client.get(url).status_code == 401, url
    assert client.get("/api/health").status_code == 200
    assert client.get("/api/me").status_code == 200


def _window(engine, name="win", dept="資訊架構部"):   # 一般使用者沒有查同部門落點（W80）
    with sessionmaker(bind=engine, expire_on_commit=False, class_=Session)() as s:
        security.create_user(s, name, "pw12345", role="dept_admin", display_name="窗口" + name, department=dept)


def test_dept_query_only_listed_columns_and_logged(client, engine, monkeypatch):
    seed(client, engine)
    _window(engine)
    monkeypatch.setattr(config, "NO_AUTH", False)
    login(client)
    assert client.get("/api/dept-query?q=10.30").status_code == 403
    login(client, "win")
    assert client.get("/api/dept-query").status_code == 400          # 沒給條件不列
    assert client.get("/api/dept-query?q=a").status_code == 400
    r = client.get("/api/dept-query?q=10.30")
    assert r.status_code == 200 and r.json()["count"] == 4           # 看得到同部門別人名下
    assert set(r.json()["items"][0]) == {"host", "name", "severity", "department", "owner",
                                         "effective_due", "progress", "close_status", "port"}
    assert "SECRET" not in r.text
    assert any(i["action"] == "dept_query" for i in client.get("/api/my-activity").json()["items"])


def test_dept_query_not_other_department(client, engine, monkeypatch):
    seed(client, engine)
    with sessionmaker(bind=engine, expire_on_commit=False, class_=Session)() as s:
        security.create_user(s, "other", "pw12345", role="dept_admin", display_name="虛竹", department="網路部")
        security.create_user(s, "nodept", "pw12345", role="dept_admin", display_name="無名")
    monkeypatch.setattr(config, "NO_AUTH", False)
    login(client, "other")
    assert client.get("/api/dept-query?q=10.30").json()["count"] == 0
    login(client, "nodept")
    assert client.get("/api/dept-query?q=10.30").status_code == 403


def test_full_snapshot_leak_closed(client, engine, monkeypatch):
    """漏洞 1：/api/snapshot?full=1 原本不用登入就拿到所有人整列原始資料。"""
    seed(client, engine)
    monkeypatch.setattr(config, "NO_AUTH", False)
    client.post("/api/logout")
    assert client.get("/api/snapshot?full=1").status_code == 401
    login(client)
    r = client.get("/api/snapshot?full=1")
    assert "SECRET-0" in r.text and "SECRET-1" in r.text          # 自己名下：整列都有
    assert "SECRET-2" not in r.text and "SECRET-3" not in r.text  # 別人名下：沒有


def test_history_needs_read_scope(client, engine, monkeypatch):
    """漏洞 2：任何登入者可看任一列歷程。"""
    seed(client, engine)
    ids = {f["host"]: f["id"] for f in client.get("/api/findings").json()}
    monkeypatch.setattr(config, "NO_AUTH", False)
    login(client)
    assert client.get("/api/findings/%d/history" % ids["10.30.5.0"]).status_code == 200
    assert client.get("/api/findings/%d/history" % ids["10.30.5.2"]).status_code == 403
