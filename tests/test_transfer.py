"""W26 整批轉單：負責人與部門一起換、轉單紀錄、整批收回、資安 Excel 三種情況、跨部門改單擋下。"""
from __future__ import annotations

import datetime as dt
import os
import subprocess
import sys
from pathlib import Path

import pytest
from sqlalchemy import inspect
from sqlalchemy.orm import Session, sessionmaker

from webvuln import appsettings, config, mailer, query, security
from webvuln.models import Attachment, Case, DirectoryEntry, MailLog

APP = Path(__file__).resolve().parents[1]
TODAY = dt.date.today().isoformat()
A, B, C = "甲部", "乙部", "丙部"


def _row(ip, owner="王大明", dept=A, plugin="p1", **kw):
    return dict({"host": ip, "plugin_id": plugin, "sheet_key": "s", "owner": owner, "department": dept,
                 "remediation_due": "2026-04-01", "close_status": "未結案"}, **kw)


def _db(engine):
    return sessionmaker(bind=engine, expire_on_commit=False, class_=Session)()


def _users(engine):
    with _db(engine) as s:
        for name, role, disp, dept, mail in (
                ("winA", "dept_admin", "甲窗口", A, "wina@corp.test"),
                ("winA2", "dept_admin", "甲窗口二", A, None),
                ("winB", "dept_admin", "乙窗口", B, "winb@corp.test"),
                ("u_wang", "user", "王大明", A, "wang@corp.test"),
                ("u_li", "user", "李小華", B, "li@corp.test"),
                ("u_c", "user", "陳丙", C, "c@corp.test"),
                ("boss", "super_admin", "管理員", None, None)):
            security.create_user(s, name, "pw12345", role=role, display_name=disp, department=dept, email=mail)


def _login(client, name):
    client.cookies.clear()
    assert client.post("/api/login", json={"username": name, "password": "pw12345"}).status_code == 200


def _import(client, rows):
    r = client.post("/api/import", json={"findings": rows})
    assert r.status_code == 200, r.text


def _find(client):
    r = client.get("/api/findings")
    assert r.status_code == 200, r.text
    return sorted(r.json(), key=lambda f: (f["host"], f["plugin_id"]))


def _by_host(client):
    return {f["host"]: f for f in _find(client)}


def _body(ids, owner="李小華", dept=B, **kw):
    return dict({"ids": ids, "owner": owner, "department": dept, "reason": "業務移交"}, **kw)


def _preview(client, ids, **kw):
    return client.post("/api/transfers/preview", json=_body(ids, **kw))


def _transfer(client, ids, **kw):
    p = _preview(client, ids, **kw)
    assert p.status_code == 200, p.text
    r = client.post("/api/transfers", json=_body(ids, expect=p.json()["expect"], **kw))
    assert r.status_code == 200, r.text
    return r.json()


def _undo(client, no):
    return client.post("/api/transfers/%d/undo" % no)


@pytest.fixture
def world(client, engine, monkeypatch):
    """甲部王大明 3 台、陳丙（丙部）1 台；啟用登入；回 {host: finding id}。"""
    _import(client, [_row("h1", target_date=None), _row("h2"), _row("h3"), _row("z1", "陳丙", C)])
    _users(engine)
    ids = {f["host"]: f["id"] for f in _find(client)}
    monkeypatch.setattr(config, "NO_AUTH", False)
    _login(client, "winA")
    return ids


def _as(client, name):
    _login(client, name)
    return _by_host(client)


# ── 轉出與看得到 ──
def test_window_transfers_and_scope_moves(client, engine, world):
    j = _transfer(client, [world["h1"], world["h2"]])
    assert j["changed"] == 2 and j["failed"] == [] and j["transfer_no"] == 1
    assert set(_by_host(client)) == {"h3"}                       # 原窗口看不到了
    new = _as(client, "winB")
    assert set(new) == {"h1", "h2"} and new["h1"]["owner"] == "李小華" and new["h1"]["department"] == B
    assert set(_as(client, "u_li")) == {"h1", "h2"}
    assert new["h1"]["track_note"] == "%s 轉單第1號：業務移交" % TODAY


def test_preview_lists_from_to_and_excel_notice(client, engine, world):
    p = _preview(client, [world["h1"]]).json()
    assert p["items"][0]["from"] == "甲部／王大明" and p["items"][0]["to"] == "乙部／李小華"
    assert p["hosts"] == 1 and p["will_change"] == 1 and "另外通知資安" in p["notice"]
    with _db(engine) as s:
        assert s.query(Case).filter(Case.owner_override.isnot(None)).count() == 0   # 預覽不寫入


def test_reason_and_department_required(client, world):
    assert _preview(client, [world["h1"]], reason="  ").status_code == 400
    assert _preview(client, [world["h1"]], dept="").status_code == 400
    assert _preview(client, [world["h1"]], owner="").status_code == 400
    assert _preview(client, [world["h1"]], dept="不存在部").status_code == 400
    assert client.post("/api/transfers", json=_body([world["h1"]])).status_code == 400   # 沒預覽不能送


def test_who_may_transfer(client, world):
    _login(client, "u_wang")   # 負責人本人直接呼叫 API
    assert _preview(client, [world["h1"]]).status_code == 403
    assert client.post("/api/transfers", json=_body([world["h1"]], expect={})).status_code == 403
    _login(client, "winB")     # 別部門窗口轉不了甲部的
    p = _preview(client, [world["h1"]]).json()
    assert p["will_change"] == 0 and p["no_permission"] == 1
    client.cookies.clear()
    assert _preview(client, [world["h1"]]).status_code == 401
    _login(client, "boss")
    assert _transfer(client, [world["h1"], world["z1"]])["changed"] == 2


def test_one_item_fails_whole_item(client, engine, world, monkeypatch):
    from webvuln import transfers

    def boom(*a, **k):
        raise ValueError("測試失敗")
    monkeypatch.setattr(transfers, "_attach_sig", boom)
    p = _preview(client, [world["h1"]]).json()
    j = client.post("/api/transfers", json=_body([world["h1"]], expect=p["expect"])).json()
    assert j["changed"] == 0 and j["transfer_no"] is None
    f = _by_host(client)["h1"]
    assert f["owner"] == "王大明" and f["department"] == A and not f["track_note"]


# ── 收回 ──
def test_undo_by_transferor_restores_everything(client, engine, world):
    _login(client, "boss")
    client.post("/api/findings/%d/overlay" % world["h1"],
                json={"set_target": True, "target_date": "2027-03-01", "set_note": True, "note": "舊備註",
                      "set_progress": True, "progress": "處理中"})
    _login(client, "winA")
    no = _transfer(client, [world["h1"]], clear_target=True)["transfer_no"]
    f = _as(client, "winB")["h1"]
    assert f["target_date"] is None and f["progress"] == "處理中" and "舊備註" in f["track_note"]
    _login(client, "winA")
    r = _undo(client, no)
    assert r.status_code == 200, r.text
    assert r.json()["reverted"] == 1 and r.json()["kept"] == []
    f = _by_host(client)["h1"]
    assert (f["owner"], f["department"], f["target_date"], f["progress"]) == ("王大明", A, "2027-03-01", "處理中")
    assert "轉單第1號：業務移交" in f["track_note"] and "收回轉單第1號" in f["track_note"]
    with _db(engine) as s:
        c = s.query(Case).filter(Case.host == "h1").one()
        assert c.owner_override is None and c.department_override is None
    d = client.get("/api/transfers/%d" % no).json()
    assert d["status"] == "已收回" and d["reverted_by"] == "winA"


@pytest.mark.parametrize("who", ["winA2", "winB", "u_wang", "u_li"])
def test_undo_by_others_blocked(client, world, who):
    no = _transfer(client, [world["h1"]])["transfer_no"]
    _login(client, who)
    assert _undo(client, no).status_code == 403
    assert _as(client, "winB")["h1"]["owner"] == "李小華"


def test_undo_blocked_after_transferor_role_changes(client, engine, world):
    no = _transfer(client, [world["h1"]])["transfer_no"]
    with _db(engine) as s:
        from webvuln.models import User
        u = s.query(User).filter(User.username == "winA").one()
        u.department = C
        s.commit()
    r = _undo(client, no)
    assert r.status_code == 200 and r.json()["reverted"] == 0 and "部門" in r.json()["kept"][0]["reason"]


def _touch(client, engine, fid, how):
    _login(client, "winB")
    url = "/api/findings/%d/overlay" % fid
    if how == "progress":
        assert client.post(url, json={"set_progress": True, "progress": "處理中"}).status_code == 200
    elif how == "target":
        assert client.post(url, json={"set_target": True, "target_date": "2027-05-05"}).status_code == 200
    elif how == "note":
        assert client.post(url, json={"set_note": True, "note": "新窗口寫的"}).status_code == 200
    elif how == "attach":
        r = client.post("/api/findings/%d/attachments?name=a.txt" % fid, content=b"x")
        assert r.status_code == 200, r.text
    elif how == "attach_bulk":
        r = client.post("/api/attachments/bulk?ids=%d&name=a.txt" % fid, content=b"x")
        assert r.json()["applied"] == 1, r.text
    elif how == "owner":   # 同部門換人（照舊可用）
        with _db(engine) as s:
            security.create_user(s, "u_b2", "pw12345", role="user", display_name="乙同仁", department=B)
        assert client.post(url, json={"set_owner": True, "owner": "乙同仁"}).status_code == 200
    elif how == "retransfer":
        assert _transfer(client, [fid], owner="陳丙", dept=C)["changed"] == 1
    _login(client, "winA")


@pytest.mark.parametrize("how", ["progress", "target", "note", "attach", "attach_bulk", "owner", "retransfer"])
def test_touched_item_cannot_be_reclaimed(client, engine, world, how):
    no = _transfer(client, [world["h1"], world["h2"]])["transfer_no"]
    fid = _as(client, "winB")["h1"]["id"]
    _touch(client, engine, fid, how)
    j = _undo(client, no).json()
    assert j["reverted"] == 1 and [k["host"] for k in j["kept"]] == ["h1"], j
    assert set(_by_host(client)) == {"h2", "h3"}


def test_attachment_and_note_follow(client, engine, world):
    r = client.post("/api/findings/%d/attachments?name=wbs.txt" % world["h1"], content=b"wbs")
    assert r.status_code == 200, r.text
    no = _transfer(client, [world["h1"]])["transfer_no"]
    fid = _as(client, "winB")["h1"]["id"]
    assert [a["orig_name"] for a in client.get("/api/findings/%d/attachments" % fid).json()] == ["wbs.txt"]
    _login(client, "winA")
    assert _undo(client, no).json()["reverted"] == 1
    with _db(engine) as s:
        assert s.query(Attachment).count() == 1


def test_batch_undo_cannot_pull_back_transferred(client, world):
    r = client.post("/api/findings/bulk-overlay",
                    json={"ids": [world["h1"]], "set_progress": True, "progress": "處理中"})
    batch_no = r.json()["batch_no"]
    _transfer(client, [world["h1"]])
    j = client.post("/api/batch-edits/%d/undo" % batch_no).json()
    assert j["reverted"] == 0 and len(j["kept"]) == 1, j
    _login(client, "boss")
    j = client.post("/api/batch-edits/%d/undo" % batch_no).json()
    assert j["reverted"] == 0 and j["kept"][0]["reason"] == "已轉單，要用轉單收回", j
    assert _by_host(client)["h1"]["progress"] == "處理中"


# ── 同名 ──
def test_same_name_needs_confirmation(client, engine, world):
    with _db(engine) as s:
        for emp, dept in (("E0000001", B), ("E0000002", C)):
            s.add(DirectoryEntry(kind="person", employee_id=emp, chinese_name="林同名", department=dept,
                                 source="ad_import", enabled=True))
        s.commit()
    hit = client.get("/api/directory/search?q=林同").json()["items"]
    assert [x["department"] for x in hit] == [B, C] and all(x["employee_id"] for x in hit)
    pick = hit[0]["pick_id"]
    p = _preview(client, [world["h1"]], owner="林同名", owner_pick=pick).json()
    assert "同名的另一位也會看得到、改得到" in p["same_name_warning"]
    body = _body([world["h1"]], owner="林同名", owner_pick=pick, expect=p["expect"])
    assert client.post("/api/transfers", json=body).status_code == 409
    r = client.post("/api/transfers", json=dict(body, confirm_same_name=True))
    assert r.status_code == 200 and r.json()["changed"] == 1
    assert _preview(client, [world["h2"]], owner="打錯名").status_code == 400   # 名錄啟用後要從名錄挑


# ── 免登入模式 ──
def test_open_mode_only_logged_in_admin_can_undo(client, engine, monkeypatch):
    _import(client, [_row("h1"), _row("h2", "李小華", B)])
    _users(engine)
    no = _transfer(client, [_by_host(client)["h1"]["id"]])["transfer_no"]
    r = _undo(client, no)
    assert r.status_code == 403 and "免登入" in r.json()["detail"]
    d = client.get("/api/transfers/%d" % no).json()
    assert d["can_undo"] is False and "免登入" in d["undo_blocked"]
    _login(client, "winA")
    assert _undo(client, no).status_code == 403
    _login(client, "boss")
    assert _undo(client, no).json()["reverted"] == 1


# ── 批次與單筆不可改到別部門 ──
def test_single_edit_cross_department_blocked(client, world):
    url = "/api/findings/%d/overlay" % world["h1"]
    r = client.post(url, json={"set_department": True, "department": B})
    assert r.status_code == 400 and "轉單" in r.json()["detail"]
    ok = client.post(url, json={"set_department": True, "department": A, "set_note": True, "note": "x"})
    assert ok.status_code == 200, ok.text
    assert _by_host(client)["h1"]["department"] == A


def test_bulk_cross_department_blocked(client, world):
    body = {"ids": [world["h1"]], "set_department": True, "department": B}
    p = client.post("/api/findings/bulk-overlay/preview", json=body).json()
    assert p["will_change"] == 0 and "轉單" in p["failed"][0]["error"]
    j = client.post("/api/findings/bulk-overlay", json=body).json()
    assert j["changed"] == 0 and "轉單" in j["failed"][0]["error"]
    assert _by_host(client)["h1"]["department"] == A


def test_owner_from_other_department_blocked_same_department_ok(client, engine, world):
    with _db(engine) as s:
        for emp, name, dept in (("E1", "李小華", B), ("E2", "甲同仁", A)):
            s.add(DirectoryEntry(kind="person", employee_id=emp, chinese_name=name, department=dept,
                                 source="ad_import", enabled=True))
        s.commit()
    url = "/api/findings/%d/overlay" % world["h1"]
    r = client.post(url, json={"set_owner": True, "owner": "李小華"})
    assert r.status_code == 400 and "轉單" in r.json()["detail"]
    j = client.post("/api/findings/bulk-overlay",
                    json={"ids": [world["h2"]], "set_owner": True, "owner": "李小華"}).json()
    assert j["changed"] == 0 and "轉單" in j["failed"][0]["error"]
    assert client.post(url, json={"set_owner": True, "owner": "甲同仁"}).status_code == 200
    assert _by_host(client)["h1"]["owner"] == "甲同仁"


def test_clearing_override_cannot_move_department(client, world):
    _transfer(client, [world["h1"]])
    fid = _as(client, "winB")["h1"]["id"]
    url = "/api/findings/%d/overlay" % fid
    assert client.post(url, json={"set_department": True, "department": ""}).status_code == 400
    assert client.post(url, json={"set_owner": True, "owner": ""}).status_code == 400


# ── 預覽後被改、上限 ──
def test_changed_after_preview_blocks_all(client, world):
    ids = [world["h1"], world["h2"]]
    p = _preview(client, ids).json()
    client.post("/api/findings/%d/overlay" % world["h2"], json={"set_note": True, "note": "插隊"})
    r = client.post("/api/transfers", json=_body(ids, expect=p["expect"]))
    assert r.status_code == 409 and "重新預覽" in r.json()["detail"]
    assert _by_host(client)["h1"]["owner"] == "王大明"


def test_over_1000_refused_not_truncated(client, world):
    ids = list(range(1, 1002))
    for url, extra in (("/api/transfers/preview", {}), ("/api/transfers", {"expect": {}})):
        r = client.post(url, json=_body(ids, **extra))
        assert r.status_code == 400 and "1000" in r.json()["detail"] and "1001" in r.json()["detail"]


# ── 資安 Excel 三種情況 ──
def _after_reimport(client, engine, world, owner, dept):
    no = _transfer(client, [world["h1"]])["transfer_no"]
    _login(client, "boss")
    _import(client, [_row("h1", owner, dept), _row("h2"), _row("h3"), _row("z1", "陳丙", C)])
    with _db(engine) as s:
        c = s.query(Case).filter(Case.host == "h1").one()
        over = (c.owner_override, c.department_override)
    return no, _by_host(client)["h1"], over, client.get("/api/transfers/conflicts").json()["items"]


def test_excel_still_original_keeps_transfer(client, engine, world):
    no, f, over, cf = _after_reimport(client, engine, world, "王大明", A)
    assert (f["owner"], f["department"]) == ("李小華", B) and over == ("李小華", B) and cf == []
    _login(client, "winA")
    assert _undo(client, no).json()["reverted"] == 1       # 重新匯入後仍可收回
    assert _by_host(client)["h1"]["owner"] == "王大明"


def test_excel_caught_up_clears_override(client, engine, world):
    no, f, over, cf = _after_reimport(client, engine, world, "李小華", B)
    assert (f["owner"], f["department"]) == ("李小華", B) and over == (None, None) and cf == []
    _import(client, [_row("h1", "陳丙", C), _row("h2")])   # 之後跟著 Excel
    assert _by_host(client)["h1"]["owner"] == "陳丙"
    _login(client, "winA")
    assert _undo(client, no).json()["reverted"] == 0


@pytest.mark.parametrize("owner,dept", [("陳丙", C), ("陳丙", B), ("王大明", B)])
def test_excel_third_party_flags_conflict(client, engine, world, owner, dept):
    no, f, over, cf = _after_reimport(client, engine, world, owner, dept)
    assert (f["owner"], f["department"]) == ("李小華", B) and over == ("李小華", B)
    assert [x["host"] for x in cf] == ["h1"] and cf[0]["excel"] == "%s／%s" % (dept, owner)
    _login(client, "winB")
    assert len(client.get("/api/transfers/conflicts").json()["items"]) == 1
    for who in ("winA", "u_li"):
        _login(client, who)
        assert client.get("/api/transfers/conflicts").json()["items"] == []
    _login(client, "winA")
    r = client.post("/api/transfers/conflicts/resolve", json={"item_ids": [cf[0]["item_id"]], "choice": "excel"})
    assert r.json()["done"] == 0
    assert _undo(client, no).json()["reverted"] == 0


@pytest.mark.parametrize("choice,expected", [("system", ("李小華", B)), ("excel", ("陳丙", C))])
def test_resolve_conflict(client, engine, world, choice, expected):
    _no, _f, _over, cf = _after_reimport(client, engine, world, "陳丙", C)
    _login(client, "winB")
    r = client.post("/api/transfers/conflicts/resolve",
                    json={"item_ids": [cf[0]["item_id"]], "choice": choice})
    assert r.status_code == 200 and r.json()["done"] == 1, r.text
    _login(client, "boss")
    f = _by_host(client)["h1"]
    assert (f["owner"], f["department"]) == expected
    assert client.get("/api/transfers/conflicts").json()["items"] == []
    _import(client, [_row("h1", "陳丙", C), _row("h2")])   # 同一份再匯一次：不再重複提醒
    f = _by_host(client)["h1"]
    assert (f["owner"], f["department"]) == expected
    assert client.get("/api/transfers/conflicts").json()["items"] == []


# ── 紀錄 ──
def test_record_visible_to_both_units_only(client, world):
    no = _transfer(client, [world["h1"], world["h2"]])["transfer_no"]
    for who, n in (("winA", 1), ("winB", 1), ("boss", 1), ("u_c", 0)):
        _login(client, who)
        items = client.get("/api/transfers").json()["items"]
        assert len(items) == n, who
        if n:
            t = items[0]
            assert (t["no"], t["from"], t["to"], t["reason"], t["count"], t["hosts"]) == (
                no, "甲部／王大明", "乙部／李小華", "業務移交", 2, 2)
            assert t["at"] and t["by"] == "甲窗口"
    _login(client, "u_c")
    assert client.get("/api/transfers/%d" % no).status_code == 404


# ── 實跑情境：20 筆、統計、催辦預覽收件人、整批收回 ──
def test_twenty_rows_stats_and_reminder_preview(client, engine, monkeypatch):
    due = (dt.date.today() + dt.timedelta(days=10)).isoformat()
    _import(client, [_row("10.9.0.%d" % i, remediation_due=due) for i in range(1, 26)]
            + [_row("10.9.1.1", "李小華", B, remediation_due=due)])
    _users(engine)
    monkeypatch.setattr(config, "NO_AUTH", False)
    _login(client, "winA")

    def stats():
        with _db(engine) as s:
            return {d: query.weekly_report(s, department=d)["unresolved"] for d in (A, B)}

    def recipients():
        with _db(engine) as s:
            plan = mailer.build_plan(s, appsettings.get_email_config(s))
            return {p["owner"]: (p["count"], p["to"]) for p in plan}

    before_stats, before_mail = stats(), recipients()
    assert before_stats == {A: 25, B: 1} and before_mail["王大明"] == (25, "wang@corp.test")
    ids = [f["id"] for f in _find(client)][:20]
    j = _transfer(client, ids)
    assert j["changed"] == 20 and j["hosts"] == 20
    assert len(_as(client, "winB")) == 21 and len(_as(client, "u_li")) == 21
    assert stats() == {A: 5, B: 21}
    mail = recipients()
    assert mail["李小華"] == (21, "li@corp.test") and mail["王大明"] == (5, "wang@corp.test")
    _login(client, "winA")
    assert _undo(client, j["transfer_no"]).json()["reverted"] == 20
    assert stats() == before_stats and recipients() == before_mail
    with _db(engine) as s:
        assert s.query(MailLog).count() == 0          # 全程沒有寄信


# ── 獨立檢查第 1 輪（W26-2）──
def _latest_id(engine):
    from webvuln.models import ImportBatch
    with _db(engine) as s:
        return s.query(ImportBatch.id).filter(ImportBatch.is_latest.is_(True)).scalar()


def _delete_batch(client, batch_id):
    r = client.delete("/api/batches/%d" % batch_id)
    assert r.status_code == 200, r.text


def _item(engine):
    from webvuln.models import TransferItem
    with _db(engine) as s:
        return s.query(TransferItem).order_by(TransferItem.id).first()


def _xrow(ip, owner="王大明", dept=A, **kw):
    """帶整列原始資料的列（跟真的匯入一樣；刪批後重新比對靠它）。"""
    return _row(ip, owner, dept, raw={"部門": dept, "負責人": owner}, **kw)


GOOD = [_row("h1"), _row("h2"), _row("h3"), _row("z1", "陳丙", C)]
XGOOD = [_xrow("h1"), _xrow("h2"), _xrow("h3"), _xrow("z1", "陳丙", C)]


def _h1(client):
    f = _by_host(client)["h1"]
    return f["department"], f["owner"]


def test_deleting_synced_batch_restores_transfer(client, engine, world):
    """F1：匯錯檔讓轉單被判成「Excel 已追上」，刪掉那批要把轉單值補回來。"""
    no = _transfer(client, [world["h1"]])["transfer_no"]
    _login(client, "boss")
    _import(client, [_xrow("h1", "李小華", B)] + XGOOD[1:])
    assert _item(engine).status == "synced"
    _delete_batch(client, _latest_id(engine))
    assert _item(engine).status == "applied"
    assert _h1(client) == (B, "李小華")
    _import(client, XGOOD)
    assert _h1(client) == (B, "李小華")
    assert _item(engine).status == "applied"
    _login(client, "winA")
    assert _undo(client, no).json()["reverted"] == 1


def test_deleting_middle_synced_batch_keeps_later_confirmation(client, engine, world):
    """F1：刪的是舊批、最新批仍寫新負責人 → 仍然跟著 Excel；再刪最新批才回到轉單值。"""
    _transfer(client, [world["h1"]])
    _login(client, "boss")
    caught = [_xrow("h1", "李小華", B)] + XGOOD[1:]
    _import(client, caught)
    first = _latest_id(engine)
    _import(client, caught + [_xrow("n1")])
    _delete_batch(client, first)
    assert _item(engine).status == "synced" and _h1(client) == (B, "李小華")
    _delete_batch(client, _latest_id(engine))
    assert _item(engine).status == "applied" and _h1(client) == (B, "李小華")


def test_import_between_reading_rows_and_writing_is_refused(client, engine, world, monkeypatch):
    """F2：讀完清單後換了一批，不能寫到舊的那批上。"""
    from webvuln import main
    p = _preview(client, [world["h1"]]).json()
    orig = main._latest_rows
    done = []

    def hooked(db):
        rows = orig(db)
        if not done:
            done.append(1)
            db.rollback()
            _login(client, "boss")
            _import(client, GOOD)
            _login(client, "winA")
        return rows
    monkeypatch.setattr(main, "_latest_rows", hooked)
    r = client.post("/api/transfers", json=_body([world["h1"]], expect=p["expect"])).json()
    assert r["changed"] == 0 and "換了一批" in r["failed"][0]["error"], r


def test_undo_refused_when_batch_changes_after_reading_rows(client, engine, world, monkeypatch):
    from webvuln import main
    no = _transfer(client, [world["h1"]])["transfer_no"]
    orig = main._latest_rows
    done = []

    def hooked(db):
        rows = orig(db)
        if not done:
            done.append(1)
            db.rollback()
            _login(client, "boss")
            _import(client, GOOD)
            _login(client, "winA")
        return rows
    monkeypatch.setattr(main, "_latest_rows", hooked)
    r = _undo(client, no).json()
    assert r["reverted"] == 0 and "最新一批" in r["kept"][0]["reason"], r


@pytest.mark.parametrize("resolved", [False, True])
def test_conflict_survives_batch_delete(client, engine, world, resolved):
    """F3：刪最新批後，前一批仍是第三人 → 照樣列在不一致、不能被收回。"""
    no = _transfer(client, [world["h1"]])["transfer_no"]
    _login(client, "boss")
    row, good = (_xrow, XGOOD) if resolved else (_row, GOOD)   # 有／沒有原始資料都要守住
    third = [row("h1", "陳丙", C)] + good[1:]
    _import(client, third)
    _import(client, (good if resolved else third) + [row("n1")])
    _delete_batch(client, _latest_id(engine))
    items = client.get("/api/transfers/conflicts").json()["items"]
    assert [x["excel"] for x in items] == ["%s／陳丙" % C]
    assert _h1(client) == (B, "李小華")
    _login(client, "winA")
    r = _undo(client, no).json()
    assert r["reverted"] == 0 and "不一致" in r["kept"][0]["reason"], r


@pytest.mark.parametrize("payload", [{"set_department": True, "department": ""},
                                     {"set_owner": True, "owner": ""}])
def test_blank_excel_department_cannot_be_half_cleared(client, engine, world, payload):
    """F4：Excel 部門空白的弱點轉單後，只清一半要擋。"""
    _login(client, "boss")
    _import(client, [_row("h1", "王大明", None)] + GOOD[1:])
    _transfer(client, [_by_host(client)["h1"]["id"]])
    _login(client, "winB")
    r = client.post("/api/findings/%d/overlay" % _by_host(client)["h1"]["id"], json=payload)
    assert r.status_code == 400 and "轉單" in r.json()["detail"], r.text
    assert _h1(client) == (B, "李小華")


def test_current_behavior_owner_can_reassign_own_row_until_w23(client, engine, world):
    """F5：現況，W23 收緊——名錄沒啟用時，負責人本人可把自己名下的負責人欄改成別部門的人；部門欄擋。"""
    _login(client, "u_wang")
    u = "/api/findings/%d/overlay" % world["h1"]
    assert client.post(u, json={"set_department": True, "department": B}).status_code == 400
    assert client.post(u, json={"set_owner": True, "owner": "李小華"}).status_code == 200
    with _db(engine) as s:
        c = s.query(Case).filter(Case.host == "h1").first()
        assert c.owner_override == "李小華" and not c.department_override


def test_new_owner_without_mail_is_announced(client, engine, world):
    """F6"""
    expected = "以下新負責人沒有信箱，催辦可能寄不到：無信箱"
    p = _preview(client, [world["h1"]], owner="無信箱").json()
    assert p["no_mail_notice"] == expected
    assert _preview(client, [world["h1"]]).json()["no_mail_notice"] == ""
    assert _transfer(client, [world["h1"]], owner="無信箱")["no_mail_notice"] == expected


def test_admin_is_told_to_transfer_back_when_touched(client, engine, world):
    """F7"""
    no = _transfer(client, [world["h1"]])["transfer_no"]
    _login(client, "boss")
    client.post("/api/findings/%d/overlay" % _by_host(client)["h1"]["id"], json={"set_note": True, "note": "x"})
    assert _undo(client, no).json()["kept"][0]["reason"] == "之後又被改過，請用轉單改回"


# ── 資料庫升版 ──
def test_alembic_upgrade_downgrade_upgrade(tmp_path):
    # 沒裝 alembic 的直譯器略過（先把目前資料夾移出搜尋路徑，免得把 APP/alembic 資料夾當成套件）
    probe = subprocess.run([sys.executable, "-c", "import sys; sys.path.pop(0); import alembic.config"], cwd=str(APP),
                           capture_output=True)
    if probe.returncode:
        pytest.skip("這個 Python 沒裝 alembic")
    from sqlalchemy import create_engine
    url = "sqlite:///" + (tmp_path / "m.db").as_posix()
    env = dict(os.environ, WEBVULN_DB_URL=url)

    code = ("import os, sys; app = os.getcwd(); "
            "sys.path = [p for p in sys.path if os.path.abspath(p or '.') != app]; "
            "from alembic import command; from alembic.config import Config; c = Config(); "
            "c.set_main_option('script_location', os.path.join(app, 'alembic')); "   # 不讀 alembic.ini（Windows 讀中文會失敗）
            "getattr(command, sys.argv[1])(c, sys.argv[2])")

    def run(*args):
        r = subprocess.run([sys.executable, "-c", code, *args], cwd=str(APP), env=env,
                           capture_output=True, encoding="utf-8", errors="replace")
        assert r.returncode == 0, r.stderr

    def tables():
        eng = create_engine(url)
        try:
            return set(inspect(eng).get_table_names())
        finally:
            eng.dispose()
    def columns():
        eng = create_engine(url)
        try:
            return {c["name"] for c in inspect(eng).get_columns("transfer_item")}
        finally:
            eng.dispose()
    run("upgrade", "head")
    assert {"transfer", "transfer_item"} <= tables()
    run("downgrade", "b8c9d0e1f2a3")
    assert not {"synced_batch_id", "synced_override"} & columns()
    run("upgrade", "head")
    assert {"synced_batch_id", "synced_override"} <= columns()
    run("downgrade", "a7b8c9d0e1f2")
    assert not {"transfer", "transfer_item"} & tables() and "batch_edit" in tables()
    run("upgrade", "head")
    assert {"transfer", "transfer_item"} <= tables()
