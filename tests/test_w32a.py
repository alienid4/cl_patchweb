"""W32-A：V3.005 整版審查的中-1、中-2 附帶、低-2、低-3。"""
import threading

import pytest
from sqlalchemy import select

from webvuln import access, config, identity, query
from webvuln.models import DirectoryEntry, Finding, ImportBatch, RoleGrant, User
from test_w23_review3 import A, B, account, factory, imp, login, person, row


def _latest(engine):
    with factory(engine)() as s:
        return s.execute(select(Finding).join(ImportBatch, ImportBatch.id == Finding.batch_id)
                         .where(ImportBatch.is_latest.is_(True)).order_by(Finding.id)).scalars().all()


def _disable(engine, emp):
    with factory(engine)() as s:
        s.execute(select(DirectoryEntry).where(DirectoryEntry.employee_id == emp)).scalar_one().enabled = False
        s.commit()
        identity.refresh(s)


# ── 中-1：指定員編後，趨勢／新結案／週變化要跟比較表同一套 ──
def test_old_batch_follows_assignment_like_compare(client, engine, monkeypatch):
    prev = [row(1, "陳大文"), dict(row(2, "陳大文"), close_status="已結案"), row(3, "陳大文")]
    cur = [row(1, "陳大文"), dict(row(2, "陳大文"), close_status="已結案"), dict(row(3, "陳大文"), close_status="已結案")]
    imp(client, prev, name="V1.xlsx")
    imp(client, cur, name="V2.xlsx")
    with factory(engine)() as s:
        person(s, "E1", "陳大文", A)
        person(s, "E2", "陳大文", A)
        account(s, "E1", name="陳大文", emp="E1")
        account(s, "E2", name="陳大文", emp="E2")
        account(s, "boss", "super_admin")
        identity.refresh(s)
    monkeypatch.setattr(config, "NO_AUTH", False)
    login(client, "boss")
    for f in _latest(engine):
        r = client.post("/api/roles/unresolved/assign", json={"finding_id": f.id, "employee_id": "E1"})
        assert r.status_code == 200, r.text

    def nums():
        cs = client.get("/api/close-stats").json()
        m = {x["key"]: (x["prev"], x["cur"]) for x in client.get("/api/compare").json()["metrics"]}
        ch = client.get("/api/report").json()["change"]
        return (cs["new_closed"], m["unresolved"], tuple(x["open"] for x in client.get("/api/trend").json()),
                (ch["prev"], ch["now"]))

    boss = nums()
    assert boss == (1, (2, 1), (2, 1), (2, 1))
    for who, n in (("E1", 3), ("E2", 0)):   # 一般使用者沒有比較／週報（W80）；清單照指定分，同名的另一位看不到
        login(client, who)
        assert client.get("/api/compare").status_code == 403
        assert len(client.get("/api/findings?status=全部").json()) == n, who


# ── 中-2 附帶：其中一位停用，不可自動歸給剩下那位 ──
def test_disabling_one_of_same_name_keeps_unresolved(client, engine, monkeypatch):
    with factory(engine)() as s:
        person(s, "E1", "王小明", A)
        person(s, "E2", "王小明", A)
        person(s, "E3", "李獨一", A)
        account(s, "E2", name="王小明", emp="E2")
        account(s, "noemp", name="王小明")
        account(s, "boss", "super_admin")
    imp(client, [row(1, "王小明"), row(2, "李獨一")])
    _disable(engine, "E1")
    assert [f.owner_emp for f in _latest(engine)] == [None, "E3"]
    imp(client, [row(1, "王小明"), row(2, "李獨一")])          # 重匯也一樣
    assert [f.owner_emp for f in _latest(engine)] == [None, "E3"]
    with factory(engine)() as s:
        assert [f.host for f, _ in identity.unresolved(s)] == ["h1"]
    monkeypatch.setattr(config, "NO_AUTH", False)
    for uname in ("E2", "noemp"):
        login(client, uname)
        assert client.get("/api/findings").json() == [], uname
    login(client, "boss")
    r = client.post("/api/roles/unresolved/assign", json={"finding_id": _latest(engine)[0].id, "employee_id": "E2"})
    assert r.status_code == 200, r.text
    login(client, "E2")
    assert [f["host"] for f in client.get("/api/findings").json()] == ["h1"]


def test_picked_emp_survives_disabling_the_other(client, engine):
    with factory(engine)() as s:
        person(s, "E1", "王小明", A)
        person(s, "E2", "王小明", A)
        s.commit()
    imp(client, [row(1, "王小明")])
    with factory(engine)() as s:
        identity.pick(s, {__import__("webvuln.cases", fromlist=["x"]).key_str(_latest(engine)[0])},
                      s.execute(select(DirectoryEntry).where(DirectoryEntry.employee_id == "E2")).scalar_one())
        s.commit()
    _disable(engine, "E1")
    assert _latest(engine)[0].owner_emp == "E2"


# ── 低-2：快照快取清理中途被別的執行緒動到 ──
def test_snapshot_cache_concurrent_cleanup(monkeypatch):
    sig = threading.local()
    monkeypatch.setattr(query, "latest_batch", lambda s: None)
    monkeypatch.setattr(query, "override_sig", lambda s: sig.v)
    monkeypatch.setattr(query, "snapshot", lambda s, light=False: {})
    errors = []

    def other():
        sig.v = "new"
        try:
            query.snapshot_bytes(None)
        except Exception as e:  # noqa: BLE001
            errors.append(e)

    class Racy(dict):
        """清舊鍵掃到一半時，讓另一個請求插進來。"""
        fired = False

        def __iter__(self):
            for k in dict.__iter__(self):
                if not self.fired:
                    self.fired = True
                    t = threading.Thread(target=other)
                    t.start()
                    t.join(0.5)        # 有鎖時對方會等我們做完
                    self.thread = t
                yield k

    cache = Racy()
    for i in range(3):
        cache[(9, "old", True, "x%d" % i, None)] = b""
    monkeypatch.setattr(query, "_SNAP_CACHE", cache)
    sig.v = "new"
    query.snapshot_bytes(None)
    cache.thread.join(5)
    assert errors == []


# ── 低-3：同一次請求內權限只算一次；不跨請求 ──
def _window(client, engine, monkeypatch, n=12):
    with factory(engine)() as s:
        account(s, "win", "dept_admin", dept=A)
    imp(client, [row(i, "王甲") for i in range(1, n + 1)])
    monkeypatch.setattr(config, "NO_AUTH", False)
    login(client, "win")
    return [f.id for f in _latest(engine)]


def test_perm_computed_a_constant_number_of_times_per_request(client, engine, monkeypatch):
    ids = _window(client, engine, monkeypatch)
    calls, real = [], access.perm_for
    monkeypatch.setattr(access, "perm_for", lambda db, u: calls.append(1) or real(db, u))

    def count(path, body):
        calls.clear()
        r = client.post(path, json=body)
        assert r.status_code == 200, r.text
        return len(calls), r

    body = {"ids": ids, "set_progress": True, "progress": "處理中"}
    assert count("/api/export/rows", {"ids": ids})[0] <= 4
    n, pre = count("/api/findings/bulk-overlay/preview", body)
    assert n <= 4
    n, done = count("/api/findings/bulk-overlay", dict(body, expect=pre.json()["expect"]))
    assert n <= len(ids) + 4 and done.json()["changed"] == len(ids), done.text   # 套用一筆一個交易，各重查一次
    assert count("/api/batch-edits/%d/undo" % done.json()["batch_no"], {})[0] <= len(ids) + 4


def test_revoke_during_bulk_apply_stops_remaining_rows(client, engine, monkeypatch):
    from webvuln import batchedit
    with factory(engine)() as s:
        account(s, "王甲")
    imp(client, [row(i, "王甲") for i in range(1, 4)])
    monkeypatch.setattr(config, "NO_AUTH", False)
    login(client, "王甲")

    def revoke(done):          # 第一筆寫完後，另一個連線把他改成全公司唯讀（不能再寫）
        if done == 1:
            with factory(engine)() as s:
                u = s.execute(select(User).where(User.username == "王甲")).scalar_one()
                s.add(RoleGrant(user_id=u.id, role=access.COMPANY, status="active"))
                s.commit()

    monkeypatch.setattr(batchedit, "yield_to_others", revoke)
    r = client.post("/api/findings/bulk-overlay", json={"ids": [f.id for f in _latest(engine)],
                                                        "set_progress": True, "progress": "處理中"})
    assert r.status_code == 200, r.text
    assert (r.json()["changed"], len(r.json()["failed"])) == (1, 2), r.text


def test_account_ambiguity_still_matches_normalized_names(engine):
    with factory(engine)() as s:
        account(s, "a1", name="周 志明 AMY", emp="E1")
        assert not access._ambiguous(s, "周志明")
        account(s, "a2", name="周志明　EVA", emp="E2")
        assert access._ambiguous(s, "周志明")


def test_role_change_takes_effect_on_next_request(client, engine, monkeypatch):
    ids = _window(client, engine, monkeypatch, n=2)
    assert client.post("/api/export/rows", json={"ids": ids}).status_code == 200
    with factory(engine)() as s:
        s.execute(select(User).where(User.username == "win")).scalar_one().department = B
        s.commit()
    assert client.post("/api/export/rows", json={"ids": ids}).status_code == 403


def test_perm_cache_dropped_when_session_writes_or_ends_transaction(engine):
    with factory(engine)() as s:
        account(s, "u1", "user", dept=A)
        u = s.execute(select(User).where(User.username == "u1")).scalar_one()
        first = access.perm_cached(s, u)
        assert access.perm_cached(s, u) is first and not first.view_all
        s.add(RoleGrant(user_id=u.id, role=access.COMPANY, status="active"))
        s.flush()
        assert access.perm_cached(s, u).view_all
        s.execute(RoleGrant.__table__.delete())
        assert not access.perm_cached(s, u).view_all
        s.rollback()
        again = access.perm_cached(s, u)
        s.commit()
        assert access.perm_cached(s, u) is not again
