"""W34 逐筆寫入途中停權／收回角色／換部門：之後一筆都不能再寫。

「途中」用 batchedit.yield_to_others 掛勾：每筆開始前（手上沒有鎖）由另一個連線改掉操作者。"""
from __future__ import annotations

import pytest
from sqlalchemy.orm import Session, sessionmaker

from webvuln import batchedit, config, roles, security
from webvuln.models import Attachment, BatchEdit, BatchEditItem, Case, DirectoryEntry, Transfer, TransferItem, User

A, B, C = "甲部", "乙部", "丙部"
DENIED = "沒有權限，這筆沒有寫入"
KINDS = ("role", "inactive", "directory", "department")


def _db(engine):
    return sessionmaker(bind=engine, autoflush=False, expire_on_commit=False, class_=Session)()


def _row(ip, owner="王大明", dept=A, **kw):
    return dict({"host": ip, "plugin_id": "p1", "sheet_key": "s", "owner": owner, "department": dept,
                 "remediation_due": "2026-04-01", "close_status": "未結案"}, **kw)


def _ip(i):
    return "10.%d.%d.%d" % (i // 60000, i // 250 % 240, i % 250 + 1)


def _import(client, rows):
    r = client.post("/api/import", json={"findings": rows})
    assert r.status_code == 200, r.text


def _login(client, name):
    client.cookies.clear()
    assert client.post("/api/login", json={"username": name, "password": "pw12345"}).status_code == 200


def _setup(client, engine, monkeypatch, n, owner="王大明"):
    """甲部 n 台＋丙部 1 台（讓丙部、乙部是清單裡的部門）；winA 登入。回甲部的 finding id。"""
    _import(client, [_row(_ip(i), owner) for i in range(n)] + [_row("172.16.0.1", "陳丙", C),
                                                               _row("172.16.0.2", "李小華", B)])
    with _db(engine) as s:
        for name, role, disp, dept in (("winA", "dept_admin", "甲窗口", A), ("winA2", "dept_admin", "甲窗口二", A),
                                       ("u_li", "user", "李小華", B), ("winB", "dept_admin", "乙窗口", B), ("boss", "super_admin", "管理員", None)):
            security.create_user(s, name, "pw12345", role=role, display_name=disp, department=dept)
        u = s.query(User).filter_by(username="winA").one()
        u.employee_id = "W001"
        s.query(User).filter_by(username="winB").one().employee_id = "W002"
        s.add(DirectoryEntry(kind="person", employee_id="W002", chinese_name="乙窗口", department=B, enabled=True,
                             source="manual"))
        s.add(DirectoryEntry(kind="person", employee_id="W001", chinese_name="甲窗口", department=A, enabled=True,
                             source="manual"))
        for emp, name, dept in (("E001", "王大明", A), ("E002", "李小華", B), ("E003", "甲窗口二", A)):
            s.add(DirectoryEntry(kind="person", employee_id=emp, chinese_name=name, department=dept, enabled=True,
                                 source="manual"))
        s.commit()
    got = {f["host"]: f["id"] for f in client.get("/api/findings").json()}
    monkeypatch.setattr(config, "NO_AUTH", False)
    _login(client, "winA")
    return [got[_ip(i)] for i in range(n)]


def _revoke(engine, kind, name="winA"):
    with _db(engine) as s:
        u = s.query(User).filter_by(username=name).one()
        if kind == "role":
            roles.ensure_grants(s)
            roles.revoke(s, "boss", u, roles.WINDOW)
        elif kind == "inactive":
            u.is_active = False
        elif kind == "directory":
            s.query(DirectoryEntry).filter_by(employee_id=u.employee_id).one().enabled = False
        else:
            u.department = C
        s.commit()
        if kind == "role":
            assert u.role == "user"


def _at(monkeypatch, n, action):
    """第 n 筆（從 0 起算）開始前做 action：前 n 筆已 commit，第 n+1 筆還沒拿鎖。"""
    real, fired = batchedit.yield_to_others, []

    def hook(done):
        if done == n and not fired:
            fired.append(1)
            action()
        real(done)
    monkeypatch.setattr(batchedit, "yield_to_others", hook)


def _bulk(client, ids, **kw):
    r = client.post("/api/findings/bulk-overlay", json=dict({"ids": ids}, **kw))
    assert r.status_code == 200, r.text
    return r.json()


def _noted(engine):
    with _db(engine) as s:
        return s.query(Case).filter(Case.track_note.isnot(None)).count()


def _items(engine):
    with _db(engine) as s:
        return s.query(BatchEditItem).count()


# ── 批次修改 ──
@pytest.mark.parametrize("kind", KINDS)
def test_bulk_stops_writing_after_revoke(client, engine, monkeypatch, kind):
    ids = _setup(client, engine, monkeypatch, 230)
    _at(monkeypatch, 50, lambda: _revoke(engine, kind))
    j = _bulk(client, ids, set_note=True, note="途中撤權")
    assert j["changed"] == 50 and len(j["failed"]) == 180
    assert {x["error"] for x in j["failed"]} == {DENIED}
    assert _noted(engine) == 50 and _items(engine) == 50      # 復原紀錄只含已寫入的筆


def test_bulk_downgraded_owner_cannot_keep_reassigning(client, engine, monkeypatch):
    """收回窗口角色後仍能改自己名下的備註，但不能再換負責人。"""
    ids = _setup(client, engine, monkeypatch, 60, owner="甲窗口")
    _at(monkeypatch, 20, lambda: _revoke(engine, "role"))
    j = _bulk(client, ids, set_owner=True, owner="甲窗口二")
    assert j["changed"] == 20 and len(j["failed"]) == 40
    with _db(engine) as s:
        assert s.query(Case).filter(Case.owner_override.isnot(None)).count() == 20


def test_bulk_open_mode_unchanged(client, engine, monkeypatch):
    _import(client, [_row(_ip(i)) for i in range(60)])
    ids = [f["id"] for f in client.get("/api/findings").json()]
    j = _bulk(client, ids, set_note=True, note="免登入")
    assert j["changed"] == 60 and j["failed"] == []


# ── 批次附件 ──
@pytest.mark.parametrize("kind", KINDS)
def test_bulk_attach_stops_after_revoke(client, engine, monkeypatch, kind):
    ids = _setup(client, engine, monkeypatch, 60)
    _at(monkeypatch, 20, lambda: _revoke(engine, kind))
    r = client.post("/api/attachments/bulk?ids=%s&name=a.txt" % ",".join(map(str, ids)), content=b"x")
    assert r.status_code == 200, r.text
    j = r.json()
    assert j["applied"] == 20 and len(j["failed"]) + len(j["skipped"]) == 40
    with _db(engine) as s:
        assert s.query(Attachment).count() == 20 and s.query(BatchEditItem).count() == 20


# ── 轉單 ──
def _transfer_body(ids, **kw):
    return dict({"ids": ids, "owner": "李小華", "department": B, "reason": "業務移交"}, **kw)


def _transfer(client, ids):
    p = client.post("/api/transfers/preview", json=_transfer_body(ids))
    assert p.status_code == 200, p.text
    r = client.post("/api/transfers", json=_transfer_body(ids, expect=p.json()["expect"]))
    assert r.status_code == 200, r.text
    return r.json()


@pytest.mark.parametrize("kind", KINDS)
def test_transfer_stops_after_revoke(client, engine, monkeypatch, kind):
    ids = _setup(client, engine, monkeypatch, 60)
    _at(monkeypatch, 20, lambda: _revoke(engine, kind))
    j = _transfer(client, ids)
    assert j["changed"] == 20 and len(j["failed"]) == 40
    with _db(engine) as s:
        assert s.query(TransferItem).count() == 20


def test_transfer_role_revoked_stops_even_for_own_rows(client, engine, monkeypatch):
    """收回窗口角色後，自己名下的也不能再轉（一般使用者沒有轉單權）。"""
    ids = _setup(client, engine, monkeypatch, 60, owner="甲窗口")
    _at(monkeypatch, 20, lambda: _revoke(engine, "role"))
    assert _transfer(client, ids)["changed"] == 20


@pytest.mark.parametrize("kind", KINDS)
def test_transfer_undo_stops_after_revoke(client, engine, monkeypatch, kind):
    ids = _setup(client, engine, monkeypatch, 60)
    no = _transfer(client, ids)["transfer_no"]
    _at(monkeypatch, 20, lambda: _revoke(engine, kind))
    r = client.post("/api/transfers/%d/undo" % no)
    assert r.status_code == 200, r.text
    assert r.json()["reverted"] == 20 and len(r.json()["kept"]) == 40
    with _db(engine) as s:
        assert s.query(TransferItem).filter_by(status="reverted").count() == 20
        # 停用／收回窗口角色：剩下的不改紀錄；只是換部門：照原本逐筆判斷，記下「不是你部門的」
        assert s.query(TransferItem).filter(TransferItem.reason.isnot(None)).count() == (40 if kind == "department" else 0)


@pytest.mark.parametrize("kind", KINDS)
def test_transfer_resolve_stops_after_revoke(client, engine, monkeypatch, kind):
    ids = _setup(client, engine, monkeypatch, 30)
    _transfer(client, ids)
    monkeypatch.setattr(config, "NO_AUTH", True)
    client.cookies.clear()
    _import(client, [_row(_ip(i), "甲窗口二", A) for i in range(30)] + [_row("172.16.0.1", "陳丙", C)])
    monkeypatch.setattr(config, "NO_AUTH", False)
    _login(client, "winB")   # 與 Excel 不一致只有接收部門的窗口（與管理員）能選
    cf = client.get("/api/transfers/conflicts").json()["items"]
    assert len(cf) == 30
    _at(monkeypatch, 10, lambda: _revoke(engine, kind, "winB"))
    r = client.post("/api/transfers/conflicts/resolve",
                    json={"item_ids": [x["item_id"] for x in cf], "choice": "system"})
    assert r.status_code == 200, r.text
    assert r.json()["done"] == 10 and len(r.json()["failed"]) == 20


# ── 整批復原 ──
@pytest.mark.parametrize("kind", KINDS)
def test_batch_undo_stops_after_revoke(client, engine, monkeypatch, kind):
    ids = _setup(client, engine, monkeypatch, 60)
    no = _bulk(client, ids, set_note=True, note="先寫")["batch_no"]
    _at(monkeypatch, 20, lambda: _revoke(engine, kind))
    r = client.post("/api/batch-edits/%d/undo" % no)
    assert r.status_code == 200, r.text
    assert r.json()["reverted"] == 20 and len(r.json()["kept"]) == 40
    assert _noted(engine) == 40
    with _db(engine) as s:
        assert s.query(BatchEditItem).filter_by(status="reverted").count() == 20
        # 停用：剩下的不改紀錄狀態；收回角色／換部門：照原本逐筆判斷，記成「沒復原（沒有權限）」
        left = "applied" if kind in ("inactive", "directory") else "kept"
        assert s.query(BatchEditItem).filter_by(status=left).count() == 40


def test_undo_others_batch_stops_when_super_downgraded(client, engine, monkeypatch):
    ids = _setup(client, engine, monkeypatch, 60)
    no = _bulk(client, ids, set_note=True, note="窗口寫的")["batch_no"]
    with _db(engine) as s:
        security.create_user(s, "boss2", "pw12345", role="super_admin", display_name="管理員二")
        s.commit()
    _login(client, "boss2")

    def down():
        with _db(engine) as s:
            u = s.query(User).filter_by(username="boss2").one()
            u.role, u.department = "dept_admin", A   # 仍寫得到甲部，但不能復原別人的批次
            s.commit()
    _at(monkeypatch, 20, down)
    assert client.post("/api/batch-edits/%d/undo" % no).json()["reverted"] == 20


# ── 貼上申請表 ──
@pytest.mark.parametrize("kind", KINDS)
def test_table_apply_stops_after_revoke(client, engine, monkeypatch, kind):
    _setup(client, engine, monkeypatch, 60)
    text = "IP\t弱點編號\t處理進度\n" + "\n".join("%s\tp1\t處理中" % _ip(i) for i in range(60))
    pv = client.post("/api/table-import/preview", json={"text": text}).json()
    assert pv["can_apply"], pv["blockers"]
    _at(monkeypatch, 20, lambda: _revoke(engine, kind))
    r = client.post("/api/table-import/apply", json={"text": text, "expect": pv["expect"]})
    assert r.status_code == 200, r.text
    assert r.json()["changed"] == 20 and len(r.json()["failed"]) == 40
    assert _items(engine) == 20
