"""W25 AI 表格匯入：每條規則一個正常、一個錯誤案例。全部走 HTTP（免登入或真登入）。"""
from __future__ import annotations

import datetime as dt
import json
from pathlib import Path

import re

import pytest
from sqlalchemy.orm import Session, sessionmaker

from webvuln import config, security
from webvuln.models import AuditLog, BatchEdit, Case, DirectoryEntry, Finding, Transfer

_APP = Path(__file__).resolve().parents[1]


def _fac(engine):
    return sessionmaker(bind=engine, expire_on_commit=False, class_=Session)


def _row(ip, plugin="p1", owner="王大明", dept="甲部", **kw):
    return dict({"host": ip, "plugin_id": plugin, "name": "弱點" + plugin, "sheet_key": "s", "owner": owner,
                 "department": dept, "remediation_due": "2026-04-01", "close_status": "未結案"}, **kw)


def _import(client, rows):
    r = client.post("/api/import", json={"findings": rows})
    assert r.status_code == 200, r.text


def _people(engine, extra=()):
    """名錄：王大明(甲部)、李小華(甲部)、陳小美(乙部)、兩位林同名。"""
    with _fac(engine)() as s:
        for emp, name, dep in (("E001", "王大明", "甲部"), ("E002", "李小華", "甲部"), ("E003", "陳小美", "乙部"),
                               ("E004", "林同名", "甲部"), ("E005", "林同名", "甲部")) + tuple(extra):
            s.add(DirectoryEntry(kind="person", source="ad_import", employee_id=emp, chinese_name=name,
                                 display_name=name, department=dep, email=emp + "@example.test", enabled=True))
        s.commit()


@pytest.fixture
def data(client, engine):
    _import(client, [_row("10.0.0.%d" % i) for i in range(1, 5)] +
            [_row("10.0.0.1", "p2"), _row("10.0.0.9", owner="陳小美", dept="乙部")])
    _people(engine)
    return client


def _state(engine):
    """(ip, plugin) → 目前值。"""
    with _fac(engine)() as s:
        cs = {c.vuln_key: c for c in s.query(Case).all()}
        from webvuln import cases
        out = {}
        for f in s.query(Finding).all():
            c = cs.get(cases.key_str(f))
            out[(f.host, f.plugin_id)] = (f.owner, f.department, c.status if c else "",
                                          c.target_date.isoformat() if c and c.target_date else None,
                                          c.track_note if c else None)
        return out


def _preview(client, text, **choices):
    r = client.post("/api/table-import/preview", json={"text": text, "choices": choices})
    assert r.status_code == 200, r.text
    return r.json()


def _apply(client, text, pv, **choices):
    return client.post("/api/table-import/apply", json={"text": text, "choices": choices, "expect": pv["expect"]})


def _run(client, text, **choices):
    pv = _preview(client, text, **choices)
    assert pv["can_apply"], (pv["blockers"], pv["errors"], pv["groups"])
    r = _apply(client, text, pv, **choices)
    assert r.status_code == 200, r.text
    return r.json()


def T(*rows, head="IP\t弱點編號\t處理進度"):
    return "\n".join([head] + list(rows))


def _items(pv):
    return [i for g in pv["groups"] for i in g["items"]]


# ── 兩種貼法 ──
def test_tab_paste_two_columns_only_status(data, engine):
    """最常見：IP、處理進度兩欄。弱點編號空白 → 不自動勾選。"""
    text = "IP\t處理進度\n10.0.0.2-3\t展延送審中"
    pv = _preview(data, text)
    assert [i["selected"] for i in _items(pv)] == [False, False] and not pv["can_apply"]
    tick = {str(i["id"]): True for i in _items(pv)}
    res = _run(data, text, tick=tick)
    assert res["changed"] == 2
    st = _state(engine)
    assert st[("10.0.0.2", "p1")][2] == "展延送審中" and st[("10.0.0.4", "p1")][2] == ""


def test_markdown_paste_with_surrounding_text_and_todo(data, engine):
    text = ("好的，以下是整理結果：\n\n| 組別 | IP | 弱點編號 | 處理進度 |\n|---|---|---|---|\n"
            "| 1 | 10.0.0.1、10.0.0.2 | p1 | 處理中 |\n\n要你確認：\n- 第 1 組的日期不明確\n")
    pv = _preview(data, text)
    assert pv["todo"] == ["- 第 1 組的日期不明確"] and not pv["can_apply"]
    assert any("要你確認" in b for b in pv["blockers"])
    assert _run(data, text, ack_todo=True)["changed"] == 2
    assert _preview(data, text.replace("- 第 1 組的日期不明確", "無"))["todo"] == []


def test_no_table_and_broken_table(data):
    assert "找不到表格" in _preview(data, "請幫我把 10.0.0.1 改成處理中")["errors"][0]["message"]
    broken = T("10.0.0.1\tp1\t處理中", "（中間的說明）", "10.0.0.2\tp1\t處理中")
    assert "斷掉" in _preview(data, broken)["errors"][0]["message"]
    md = "| IP | 處理進度 |\n|--|--|\n| 10.0.0.1 | 處理中 |\n\n| 10.0.0.2 | 處理中 |"
    assert "斷掉" in _preview(data, md)["errors"][0]["message"]
    more = "| IP | 原因 |\n|--|--|\n| 10.0.0.1 | 甲|乙 |"
    assert "欄數" in _preview(data, more)["errors"][0]["message"]


# ── 欄位 ──
def test_column_order_free_and_missing_ip(data):
    pv = _preview(data, "處理進度\tIP\t弱點編號\n處理中\t10.0.0.2\tp1")
    assert pv["errors"] == [] and pv["totals"]["will_change"] == 1
    pv = _preview(data, "弱點編號\t處理進度\np1\t處理中")
    assert "IP" in pv["errors"][0]["message"]
    pv = _preview(data, T("\tp1\t處理中"))
    assert pv["errors"][0] == {"row": 1, "column": "IP", "message": "IP 必填"}


def test_unknown_column_is_announced_and_needs_ack(data, engine):
    text = "IP\t弱點編號\t處理進度\t變更時間\n10.0.0.2\tp1\t處理中\t2026/1/1"
    pv = _preview(data, text)
    assert pv["unknown_columns"] == ["變更時間"] and not pv["can_apply"]
    assert any("這欄不會匯入" in b for b in pv["blockers"])
    r = _apply(data, text, pv)
    assert r.status_code == 400 and _state(engine)[("10.0.0.2", "p1")][2] == ""
    assert _run(data, text, ack_unknown=True)["changed"] == 1


def test_duplicate_column_rejected(data):
    pv = _preview(data, "IP\tIP\n10.0.0.1\t10.0.0.2")
    assert "兩次" in pv["errors"][0]["message"]


@pytest.mark.parametrize("ip", ["10.0.0.5-2", "10.0.0.300", "10.0.0", "abc", "10.0.0.1:443", "10.0.0.1-10.0.1.3"])
def test_bad_ip_rejects_whole_paste(data, engine, ip):
    pv = _preview(data, T("10.0.0.2\tp1\t處理中", "%s\tp1\t處理中" % ip))
    assert pv["errors"][0]["row"] == 2 and pv["errors"][0]["column"] == "IP" and pv["groups"] == []
    r = _apply(data, T("10.0.0.2\tp1\t處理中", "%s\tp1\t處理中" % ip), pv)
    assert r.status_code == 400 and _state(engine)[("10.0.0.2", "p1")][2] == ""


def test_ip_forms_range_and_list():
    from webvuln import tableimport
    for cell in ("10.1.2.111-116", "10.1.2.111～116", "10.1.2.111－10.1.2.116", "１０.１.２.１１１ - １１６"):
        assert tableimport.expand_ips(cell) == (["10.1.2.%d" % i for i in range(111, 117)], [])
    assert tableimport.expand_ips("10.1.2.1、10.1.2.3, 10.1.2.1")[0] == ["10.1.2.1", "10.1.2.3"]


def test_date_ok_and_bad(data, engine):
    head = "IP\t弱點編號\t預計完成日"
    pv = _preview(data, T("10.0.0.2\tp1\t115/6/30", head=head))
    assert pv["errors"][0]["column"] == "預計完成日" and pv["errors"][0]["row"] == 1
    assert _preview(data, T("10.0.0.2\tp1\t2026/02/30", head=head))["errors"]
    _run(data, T("10.0.0.2\tp1\t2026/6/30", head=head))
    assert _state(engine)[("10.0.0.2", "p1")][3] == "2026-06-30"


def test_blank_never_clears(data, engine):
    head = "IP\t弱點編號\t處理進度\t預計完成日\t負責人\t部門\t原因"
    _run(data, T("10.0.0.2\tp1\t處理中\t2026/6/30\t\t\t第一次", head=head))
    before = _state(engine)[("10.0.0.2", "p1")]
    pv = _preview(data, T("10.0.0.2\tp1\t\t\t\t\t", head=head))
    assert pv["totals"]["will_change"] == 0 and not pv["can_apply"]
    _run(data, T("10.0.0.2\tp1\t要申請展延\t\t\t\t", head=head))
    after = _state(engine)[("10.0.0.2", "p1")]
    assert after[2] == "要申請展延" and after[3] == before[3] and after[4] == before[4] and after[0] == before[0]


def test_reason_is_appended(data, engine):
    head = "IP\t弱點編號\t原因"
    _run(data, T("10.0.0.2\tp1\t系統汰換", head=head))
    _run(data, T("10.0.0.2\tp1\t等廠商", head=head))
    note = _state(engine)[("10.0.0.2", "p1")][4]
    assert "系統汰換" in note and note.splitlines()[-1].endswith("等廠商") and len(note.splitlines()) == 2


# ── 狀態 ──
def test_progress_display_and_system_values(data):
    from webvuln import logic, tableimport
    for v in ("處理中", "要申請展延", "要申請例外", "展延送審中", "例外送審中", "等複掃"):
        assert tableimport.parse_progress(v) == (v, False)
        assert tableimport.parse_progress(logic.progress_display(v)) == (v, False)
    assert tableimport.parse_progress("結案申請中") == ("等複掃", False)


@pytest.mark.parametrize("bad", ["資安已確認結案", "資安已確認結案（待 Excel 更新）", "已結案", "隨便"])
def test_progress_not_allowed(data, bad):
    pv = _preview(data, T("10.0.0.2\tp1\t%s" % bad))
    assert pv["errors"][0]["column"] == "處理進度"


@pytest.mark.parametrize("word", ["已送資安", "等資安改 Excel", "已送完、等資安改 Excel"])
def test_ambiguous_progress_must_be_picked(data, engine, word):
    text = T("10.0.0.2\tp1\t%s" % word)
    pv = _preview(data, text)
    assert pv["groups"][0]["need_progress_choice"] and pv["groups"][0]["blocked"] and not pv["can_apply"]
    assert not _preview(data, text, progress={"1": "處理中"})["can_apply"]   # 只能選三種
    _run(data, text, progress={"1": "例外送審中"})
    assert _state(engine)[("10.0.0.2", "p1")][2] == "例外送審中"


# ── 台數 ──
def test_count_mismatch_needs_ack_and_is_logged(data, engine):
    head = "IP\t弱點編號\t申請書台數\t處理進度"
    text = T("10.0.0.1-2\tp1\t3\t處理中", "10.0.0.3\tp1\t1\t處理中", head=head)
    pv = _preview(data, text)
    g1, g2 = pv["groups"]
    assert g1["count_mismatch"] and g1["blocked"] and g1["ip_count"] == 2 and not g2["blocked"]
    assert pv["totals"]["will_change"] == 1   # 只停那一組
    _run(data, text, ack_count=[1])
    with _fac(engine)() as s:
        a = s.query(AuditLog).filter(AuditLog.action == "table_import").one()
        assert "第1列 申請書3台／展開2台" in a.detail
    log = data.get("/api/my-activity").json()["items"]
    mine = [x for x in log if x["action"] == "table_import"][0]
    assert mine["action_label"] == "貼上申請表匯入" and "rows" not in mine["detail"]
    assert _preview(data, T("10.0.0.4\tp1\t幾台\t處理中", head=head))["errors"][0]["column"] == "申請書台數"


def test_missing_host_and_unknown_plugin(data):
    pv = _preview(data, T("10.0.0.2、10.0.0.77\tp1\t處理中", "10.0.0.3\tp9\t處理中"))
    assert pv["groups"][0]["missing_hosts"] == ["10.0.0.77"] and pv["groups"][0]["hit"] == 1
    assert pv["groups"][1]["unknown_plugins"] == ["p9"] and pv["groups"][1]["no_plugin_hosts"] == ["10.0.0.3"]
    assert pv["groups"][1]["hit"] == 0


def test_excel_closed_rows_not_listed(client, engine):
    _import(client, [_row("10.0.0.1"), _row("10.0.0.1", "p2", close_status="已結案")])
    pv = _preview(client, T("10.0.0.1\t\t處理中"))
    assert pv["groups"][0]["hit"] == 1 and pv["groups"][0]["closed_skipped"] == 1


# ── 同一筆在兩組 ──
def test_same_finding_in_two_groups_must_be_picked(data, engine):
    text = T("10.0.0.2\tp1\t處理中", "10.0.0.2-3\tp1\t要申請展延")
    pv = _preview(data, text)
    assert len(pv["conflicts"]) == 1 and pv["conflicts"][0]["rows"] == [1, 2] and not pv["can_apply"]
    assert _apply(data, text, pv).status_code == 400
    fid = str(pv["conflicts"][0]["id"])
    res = _run(data, text, assign={fid: 1})
    st = _state(engine)
    assert res["changed"] == 2 and st[("10.0.0.2", "p1")][2] == "處理中" and st[("10.0.0.3", "p1")][2] == "要申請展延"
    pv = _preview(data, T("10.0.0.4\tp1\t處理中", "10.0.0.4\tp1\t要申請展延"), assign={str(_items(_preview(
        data, T("10.0.0.4\tp1\t處理中")))[0]["id"]): 0})
    assert pv["totals"]["will_change"] == 0   # 兩組都不套用


# ── 負責人 ──
def test_only_owner_column_then_batch_undo(data, engine):
    text = "IP\t負責人\n10.0.0.2-3\t李小華"
    tick = {str(i["id"]): True for i in _items(_preview(data, text))}
    res = _run(data, text, tick=tick)
    assert res["changed"] == 2 and res["batch_no"] and not res["transfer_nos"]
    st = _state(engine)
    assert st[("10.0.0.2", "p1")][:2] == ("李小華", "甲部")   # 部門不自動連動
    u = data.post("/api/batch-edits/%d/undo" % res["batch_no"]).json()
    assert u["reverted"] == 2 and not u["kept"]
    assert _state(engine)[("10.0.0.2", "p1")][:2] == ("王大明", "甲部")


def test_owner_not_found_blocks_that_row(data):
    pv = _preview(data, "IP\t弱點編號\t負責人\n10.0.0.2\tp1\t查無此人\n10.0.0.3\tp1\t李小華")
    assert "第 1 列" in pv["groups"][0]["blocked"] and "查無此人" in pv["groups"][0]["blocked"]
    assert not pv["groups"][1]["blocked"] and pv["totals"]["will_change"] == 1


def test_same_name_pick_or_employee_id(data, engine):
    text = "IP\t弱點編號\t負責人\n10.0.0.2\tp1\t林同名"
    pv = _preview(data, text)
    g = pv["groups"][0]
    assert "同名" in g["blocked"] and len(g["owner_candidates"]) == 2 and not pv["can_apply"]
    assert not _preview(data, text, owner_pick={"1": g["owner_candidates"][0]["pick_id"]})["groups"][0]["blocked"]
    assert not _preview(data, text.replace("林同名", "林同名(E005)"))["groups"][0]["blocked"]
    assert "查無" in _preview(data, text.replace("林同名", "林同名（E999）"))["groups"][0]["blocked"]
    _run(data, text, owner_pick={"1": g["owner_candidates"][1]["pick_id"]})
    assert _state(engine)[("10.0.0.2", "p1")][0] == "林同名"


def test_owner_from_other_department_is_hinted_and_blocked_like_w26(data):
    pv = _preview(data, "IP\t弱點編號\t負責人\n10.0.0.2\tp1\t陳小美")
    it = _items(pv)[0]
    assert "名錄部門是 乙部" in it["hints"][0] and "轉單" in it["error"] and not pv["can_apply"]


def test_department_must_exist_and_needs_owner(data):
    head = "IP\t弱點編號\t負責人\t部門\t原因"
    pv = _preview(data, T("10.0.0.2\tp1\t陳小美\t不存在部\t換人", head=head))
    assert "部門" in pv["groups"][0]["blocked"]
    pv = _preview(data, T("10.0.0.2\tp1\t\t乙部\t換人", head=head))
    assert "兩欄一起填" in _items(pv)[0]["error"]


# ── 轉單 ──
XFER_HEAD = "IP\t弱點編號\t處理進度\t負責人\t部門\t原因"


def test_owner_and_department_is_transfer_and_needs_reason(data, engine):
    pv = _preview(data, T("10.0.0.2\tp1\t\t陳小美\t乙部\t", head=XFER_HEAD))
    assert "原因必填" in _items(pv)[0]["error"] and not pv["can_apply"]
    res = _run(data, T("10.0.0.2\tp1\t\t陳小美\t乙部\t組織調整", head=XFER_HEAD))
    assert res["transfer_nos"] and res["batch_no"] is None and "Excel" in res["notice"]
    st = _state(engine)[("10.0.0.2", "p1")]
    assert st[:2] == ("陳小美", "乙部") and "轉單第" in st[4]


def test_transfer_with_progress_is_one_transaction_and_both_undoable(data, engine):
    res = _run(data, T("10.0.0.2\tp1\t處理中\t陳小美\t乙部\t組織調整", "10.0.0.3\tp1\t處理中\t\t\t", head=XFER_HEAD))
    assert res["changed"] == 2 and res["batch_no"] and len(res["transfer_nos"]) == 1
    assert _state(engine)[("10.0.0.2", "p1")][:3] == ("陳小美", "乙部", "處理中")
    # 轉單後直接用批次復原 → 轉單那筆擋下
    u = data.post("/api/batch-edits/%d/undo" % res["batch_no"]).json()
    assert u["reverted"] == 1 and "轉單" in u["kept"][0]["reason"]
    # 先收回轉單，再整批復原 → 全部回到原狀
    assert data.post("/api/login", json=_super(engine)).status_code == 200
    t = data.post("/api/transfers/%d/undo" % res["transfer_nos"][0]).json()
    assert t["reverted"] == 1, t
    u = data.post("/api/batch-edits/%d/undo" % res["batch_no"]).json()
    assert u["reverted"] == 1 and not u["kept"], u
    assert _state(engine)[("10.0.0.2", "p1")][:3] == ("王大明", "甲部", "")


def test_transfer_failure_keeps_every_field(data, engine, monkeypatch):
    """同一筆的所有欄位一起成功或一起失敗：轉單寫到一半失敗，進度也不能留下。"""
    from webvuln import transfers

    def boom(*a, **k):
        raise ValueError("故意失敗")
    text = T("10.0.0.2\tp1\t處理中\t陳小美\t乙部\t組織調整", head=XFER_HEAD)
    pv = _preview(data, text)
    monkeypatch.setattr(transfers, "_attach_sig", boom)
    r = _apply(data, text, pv).json()
    assert r["changed"] == 0 and r["failed"] and r["batch_no"] is None
    assert _state(engine)[("10.0.0.2", "p1")][:3] == ("王大明", "甲部", "")
    with _fac(engine)() as s:
        assert s.query(BatchEdit).count() == 0 and s.query(Transfer).count() == 0


def test_same_name_warning_on_transfer_needs_ack(data, engine):
    with _fac(engine)() as s:
        s.add(DirectoryEntry(kind="person", source="ad_import", employee_id="E006", chinese_name="陳小美",
                             display_name="陳小美", department="乙部", enabled=True))
        s.commit()
    text = T("10.0.0.2\tp1\t\t陳小美(E003)\t乙部\t組織調整", head=XFER_HEAD)
    pv = _preview(data, text)
    assert pv["same_name"] and not pv["can_apply"]
    assert _run(data, text, ack_same_name=True)["changed"] == 1


# ── 權限 ──
def _user(engine, name, role, display, dept):
    with _fac(engine)() as s:
        security.create_user(s, name, "pw12345", role=role, display_name=display, department=dept)
    return {"username": name, "password": "pw12345"}


def _super(engine):
    return _user(engine, "su_w25", "super_admin", "管理員", None)


def test_no_permission_rows_are_counted_not_shown(data, engine, monkeypatch):
    _allow_personal_paste(monkeypatch)
    cred = _user(engine, "u1", "user", "王大明", "甲部")
    monkeypatch.setattr(config, "NO_AUTH", False)
    assert data.post("/api/login", json=cred).status_code == 200
    pv = _preview(data, T("10.0.0.2\tp1\t處理中", "10.0.0.9\tp1\t處理中"))
    assert pv["totals"]["no_permission"] == 1 and pv["groups"][1]["items"] == []
    assert pv["groups"][1]["no_permission"] == 1 and "陳小美" not in str(pv)
    # 一般使用者不能轉單；權限看「改之前」的負責人；整筆都不改
    pv = _preview(data, T("10.0.0.2\tp1\t處理中\t陳小美\t乙部\t換人", head=XFER_HEAD))
    assert "轉單限" in _items(pv)[0]["error"] and not pv["can_apply"]
    # W23：一般使用者不能換負責人（連自己名下的也一樣），整筆都不改；只改進度照舊可以
    pv = _preview(data, "IP\t弱點編號\t處理進度\t負責人\n10.0.0.2\tp1\t處理中\t李小華")
    assert "部門窗口" in _items(pv)[0]["error"] and not pv["can_apply"]
    res = _run(data, T("10.0.0.2\tp1\t處理中"))
    assert res["changed"] == 1 and not res["failed"]
    assert _state(engine)[("10.0.0.2", "p1")][:3] == ("王大明", "甲部", "處理中")


def test_not_logged_in_cannot_use(data, engine, monkeypatch):
    monkeypatch.setattr(config, "NO_AUTH", False)
    for path in ("preview", "apply"):
        r = data.post("/api/table-import/" + path, json={"text": T("10.0.0.2\tp1\t處理中"), "choices": {}, "expect": {}})
        assert r.status_code == 401


# ── 預覽後被改、重貼、舊的那份 ──
def test_apply_requires_preview_and_rejects_changed_data(data, engine):
    text = T("10.0.0.2\tp1\t處理中")
    assert data.post("/api/table-import/apply", json={"text": text, "choices": {}}).status_code == 400
    pv = _preview(data, text)
    fid = _items(pv)[0]["id"]
    assert data.post("/api/findings/%d/overlay" % fid, json={"set_note": True, "note": "別人寫的"}).status_code == 200
    r = _apply(data, text, pv)
    assert r.status_code == 409 and _state(engine)[("10.0.0.2", "p1")][2] == ""


def test_preview_shows_last_change(data):
    text = T("10.0.0.2\tp1\t處理中")
    assert _items(_preview(data, text))[0]["last_at"] == ""
    _run(data, text)
    it = _items(_preview(data, text))[0]
    assert it["last_at"].startswith(dt.date.today().isoformat()) and it["last_by"]


def test_same_paste_again_writes_nothing(data, engine):
    head = "IP\t弱點編號\t處理進度\t預計完成日\t負責人\t部門\t原因"
    text = T("10.0.0.2\tp1\t處理中\t2026/6/30\t陳小美\t乙部\t換人", "10.0.0.3\tp1\t處理中\t\t李小華\t\t等廠商", head=head)
    _run(data, text)
    with _fac(engine)() as s:
        count = (s.query(AuditLog).count(), s.query(BatchEdit).count(), s.query(Transfer).count())
    pv = _preview(data, text)
    assert pv["seen_before"] and pv["totals"]["will_change"] == 0 and not pv["can_apply"]
    assert pv["old_warnings"] == []
    r = _apply(data, text, pv)
    assert r.status_code == 200 and "沒有差異" in r.json()["message"]
    with _fac(engine)() as s:
        assert (s.query(AuditLog).count(), s.query(BatchEdit).count(), s.query(Transfer).count()) == count


def test_later_paste_wins_and_old_paste_warns(data, engine):
    """12/20 寫過、12/23 再寫一次：以最後一次為準；再貼回舊的那份要警告、確認後才套用。"""
    head = "IP\t弱點編號\t處理進度\t預計完成日\t原因"
    old = T("10.0.0.2\tp1\t處理中\t2026/6/30\t12/20 寫的", head=head)
    new = T("10.0.0.2\tp1\t展延送審中\t2026/9/30\t12/23 寫的", head=head)
    _run(data, old)
    _run(data, new)
    st = _state(engine)[("10.0.0.2", "p1")]
    assert st[2:4] == ("展延送審中", "2026-09-30") and "12/20 寫的" in st[4] and "12/23 寫的" in st[4]
    pv = _preview(data, old)
    assert pv["old_warnings"] and not pv["can_apply"] and any("舊的那份" in b for b in pv["blockers"])
    assert _apply(data, old, pv).status_code == 400
    assert _state(engine)[("10.0.0.2", "p1")][2] == "展延送審中"
    _run(data, old, ack_old=True)
    assert _state(engine)[("10.0.0.2", "p1")][2:4] == ("處理中", "2026-06-30")


# ── 內容一律當資料、上限 ──
def test_html_in_reason_is_stored_as_text(data, engine):
    payload = "<img src=x onerror=alert(1)>"
    text = T("10.0.0.2\tp1\t" + payload, head="IP\t弱點編號\t原因")
    pv = _preview(data, text)
    assert payload in _items(pv)[0]["changes"][0]["new"]
    _run(data, text)
    assert payload in _state(engine)[("10.0.0.2", "p1")][4]
    js = (_APP / "frontend" / "js" / "tableimport.js").read_text(encoding="utf-8")
    assert "innerHTML" not in js and "html:" not in js   # 只用 textContent


def test_more_than_1000_is_refused_not_truncated(client, engine):
    _import(client, [_row("10.%d.%d.%d" % (0, i // 250, i % 250 + 1)) for i in range(1001)])
    text = "IP\t弱點編號\t處理進度\n" + "\n".join("10.0.%d.1-250\tp1\t處理中" % i for i in range(5))
    pv = _preview(client, text)
    assert pv["totals"]["selected"] == 1001 and not pv["can_apply"]
    assert any("1000" in b for b in pv["blockers"])
    assert _apply(client, text, pv).status_code == 400
    with _fac(engine)() as s:
        assert s.query(BatchEdit).count() == 0


# ── 給 AI 的指令：照抄定稿檔，不另寫 ──
def test_ai_prompt_is_the_approved_text():
    src = _APP.parent / "deliverables" / "A3_申請書轉表格提示詞_2026-12-29.md"
    if not src.is_file():
        pytest.skip("離線安裝包不含 deliverables/")
    block = src.read_text(encoding="utf-8").split("```text\n", 1)[1].split("\n```", 1)[0]
    shipped = (_APP / "frontend" / "config" / "ai_table_prompt.txt").read_text(encoding="utf-8")
    assert shipped.rstrip("\n") == block.rstrip("\n")


# ── W25-F1：獨立審查中風險 ──
def test_m1_same_name_owner_can_be_picked_when_only_department_changes(client, engine):
    _import(client, [_row("10.0.1.1", owner="林同名")])
    _people(engine, extra=(("E006", "林同名", "乙部"),))
    text = T("10.0.1.1\tp1\t\t林同名\t乙部\t改部門", head=XFER_HEAD)
    g = _preview(client, text)["groups"][0]
    assert len(g["owner_candidates"]) == 3 and "同名" in g["blocked"]
    pick = [c for c in g["owner_candidates"] if c["department"] == "乙部"][0]["pick_id"]
    pv = _preview(client, text, owner_pick={"1": pick})
    assert pv["same_name"] and not pv["can_apply"]   # 同名轉單仍要確認
    assert _preview(client, text, owner_pick={"1": pick}, ack_same_name=True)["can_apply"]
    by_emp = text.replace("林同名", "林同名(E006)")
    res = _run(client, by_emp, ack_same_name=True)
    assert res["transfer_nos"] and _state(engine)[("10.0.1.1", "p1")][:2] == ("林同名", "乙部")


def test_m1_wrong_employee_id_blocks_department_change(client, engine):
    _import(client, [_row("10.0.1.1", owner="林同名")])
    _people(engine)
    pv = _preview(client, T("10.0.1.1\tp1\t\t林同名(E999)\t乙部\t改部門", head=XFER_HEAD))
    assert "查無" in pv["groups"][0]["blocked"] and not pv["can_apply"]


@pytest.mark.parametrize("text", [
    'IP\t弱點編號\t原因\n10.0.0.1\tp1\t"第一行說明\n第二行重要內容"',
    'IP\t原因\t弱點編號\n10.0.0.2\t好\tp1\n10.0.0.1\t"第一行\n第二行"\tp1',
])
def test_m2_unclosed_quote_is_rejected(data, text):
    pv = _preview(data, text)
    assert pv["errors"] and "引號" in pv["errors"][0]["message"] and pv["errors"][0]["row"] >= 1
    assert not pv["can_apply"]


def test_m2_balanced_quotes_are_fine(data):
    pv = _preview(data, 'IP\t弱點編號\t原因\n10.0.0.1\tp1\t"重要" 系統\n10.0.0.2\tp1\t"整格"')
    assert pv["errors"] == [] and pv["totals"]["will_change"] == 2


@pytest.mark.parametrize("text", [
    "IP\t弱點編號\t原因\n10.0.0.1\tp1\ta\n2   10.0.0.2  p1  b",
    "組別\tIP\t弱點編號\n1\t10.0.0.1\tp1\n2   10.0.0.2  p1",
    "| IP | 原因 |\n|--|--|\n| 10.0.0.1 | a |\n另外 10.0.0.2 也要改",
    "| IP | 原因 |\n|--|--|\n| 10.0.0.1 | a |\n```\n10.0.0.2 , b",
])
def test_m2_ip_outside_table_is_rejected(data, text):
    pv = _preview(data, text)
    assert pv["errors"] and "不在表格" in pv["errors"][0]["message"] and pv["groups"] == []


def test_m3_transferred_out_rows_are_not_offered_for_attachment(data, engine, monkeypatch):
    cred = _user(engine, "win", "dept_admin", "甲窗口", "甲部")
    monkeypatch.setattr(config, "NO_AUTH", False)
    assert data.post("/api/login", json=cred).status_code == 200
    res = _run(data, T("10.0.0.2\tp1\t\t陳小美\t乙部\t移交", "10.0.0.3\tp1\t處理中\t\t\t", head=XFER_HEAD))
    assert len(res["applied_ids"]) == 2 and len(res["attach_ids"]) == 1 and res["attach_denied"] == 1
    a = data.post("/api/attachments/bulk?ids=%s&name=a.txt&kind=其他" % res["attach_ids"][0], content=b"x").json()
    assert a["applied"] == 1 and not a["skipped"]
    js = (_APP / "frontend" / "js" / "tableimport.js").read_text(encoding="utf-8")
    assert "請由新單位或管理員掛" in js and "deps.attach(res.attach_ids" in js


def test_m4_transfer_apply_does_not_reload_every_finding(client, engine):
    from sqlalchemy import event
    _import(client, [_row("10.0.0.%d" % i) for i in range(1, 6)] +
            [_row("10.9.%d.%d" % (i // 200, i % 200 + 1)) for i in range(400)])
    _people(engine)
    text = "IP\t弱點編號\t負責人\t部門\t原因\n" + "\n".join("10.0.0.%d\tp1\t陳小美\t乙部\t原因%d" % (i, i) for i in range(1, 6))
    pv = _preview(client, text)
    n = [0]

    def count(*a):
        n[0] += 1
    event.listen(engine, "before_cursor_execute", count)
    try:
        r = _apply(client, text, pv)
    finally:
        event.remove(engine, "before_cursor_execute", count)
    assert r.json()["changed"] == 5 and len(r.json()["transfer_nos"]) == 5
    assert n[0] < 800, n[0]   # 修前是「組數 × 全部弱點筆數」起跳（2000 以上）


def test_m5_locked_rows_are_unticked_and_count_matches(data):
    def shown(pv):
        return sum(1 for i in _items(pv) if i["selected"])
    pv = _preview(data, "IP\t弱點編號\t處理進度\n10.0.0.1-3\tp1\t已送資安")
    assert all(i["locked"] and not i["selected"] for i in _items(pv)) and pv["totals"]["selected"] == 0
    text = T("10.0.0.2\tp1\t處理中", "10.0.0.2-3\tp1\t要申請展延")
    pv = _preview(data, text)
    dup = [i for i in _items(pv) if i["conflict_rows"]]
    assert len(dup) == 2 and all(i["locked"] and not i["selected"] for i in dup)
    assert shown(pv) == pv["totals"]["selected"] == 1
    pv = _preview(data, text, assign={str(dup[0]["id"]): 2})
    assert [i["locked"] for i in _items(pv) if i["conflict_rows"]] == [True, False]
    assert shown(pv) == pv["totals"]["selected"] == 2
    js = (_APP / "frontend" / "js" / "tableimport.js").read_text(encoding="utf-8")
    assert "cb.checked = it.selected" in js and "it.locked" in js


def test_m6_items_have_fixed_sequence_numbers(data):
    text = T("10.0.0.1-2\t\t處理中", "10.0.0.3\tp1\t處理中")
    pv = _preview(data, text)
    assert [i["seq"] for i in _items(pv)] == list(range(1, len(_items(pv)) + 1))
    again = _preview(data, text, tick={str(_items(pv)[0]["id"]): True})
    assert [(i["seq"], i["id"]) for i in _items(again)] == [(i["seq"], i["id"]) for i in _items(pv)]
    assert "'項次'" in (_APP / "frontend" / "js" / "tableimport.js").read_text(encoding="utf-8")


def test_low_progress_options_come_from_system(data):
    from webvuln import logic, tableimport
    pv = _preview(data, T("10.0.0.2\tp1\t已送資安"))
    assert pv["progress_options"] == [[v, logic.progress_display(v)] for v in tableimport.PROGRESS_CHOICES]
    js = (_APP / "frontend" / "js" / "tableimport.js").read_text(encoding="utf-8")
    assert "preview.progress_options" in js and "展延送審中（等核准）" not in js
    assert "'說明'" in js and "'更多'" in js and "wx-sortkey" in js


# ── W25-F3：名錄規則四個入口同一套（沒匯入過 AD 名單＝自由輸入；匯入後只認名錄）──
UNCHECKED = "名錄未匯入，姓名未檢查"


@pytest.fixture(params=["empty", "manual", "ad"])
def state(request, client, engine):
    """名錄三種狀態：完全空白／只有手動新增的人／匯入過 AD 名單。"""
    _import(client, [_row("10.0.0.1"), _row("10.0.0.2")])
    if request.param == "manual":
        with _fac(engine)() as s:
            s.add(DirectoryEntry(kind="person", source="manual", employee_id="M001", chinese_name="李小華",
                                 display_name="李小華", department="甲部", email="m@example.test", enabled=True))
            s.commit()
    if request.param == "ad":
        _people(engine)
    with _fac(engine)() as s:
        security.create_user(s, "w_b", "pw12345", role="dept_admin", display_name="乙窗口", department="乙部")
    return request.param


def _first_id(client):
    return sorted(client.get("/api/findings").json(), key=lambda f: f["host"])[0]["id"]


def test_f3_table_owner_change(state, client, engine):
    text = "IP\t弱點編號\t負責人\n10.0.0.1\tp1\t隨便打"
    pv = _preview(client, text)
    if state == "ad":
        assert "查無" in pv["groups"][0]["blocked"] and not pv["can_apply"]
        assert UNCHECKED not in _items(pv)[0]["hints"]
        return
    assert pv["can_apply"] and UNCHECKED in _items(pv)[0]["hints"], pv
    assert _apply(client, text, pv).status_code == 200
    assert _state(engine)[("10.0.0.1", "p1")][0] == "隨便打"


def test_f3_table_transfer(state, client, engine):
    text = T("10.0.0.1\tp1\t\t隨便打\t乙部\t組織調整", head=XFER_HEAD)
    pv = _preview(client, text)
    if state == "ad":
        assert "查無" in pv["groups"][0]["blocked"] and not pv["can_apply"]
        return
    assert pv["can_apply"] and UNCHECKED in _items(pv)[0]["hints"], pv
    r = _apply(client, text, pv)
    assert r.status_code == 200 and r.json()["transfer_nos"], r.text
    assert _state(engine)[("10.0.0.1", "p1")][:2] == ("隨便打", "乙部")


def test_f3_unchanged_owner_has_no_mark(state, client):
    pv = _preview(client, "IP\t弱點編號\t負責人\t處理進度\n10.0.0.1\tp1\t王大明\t處理中")
    assert pv["can_apply"] and UNCHECKED not in _items(pv)[0]["hints"]


def test_f3_transfer_endpoint(state, client):
    body = {"ids": [_first_id(client)], "owner": "隨便打", "department": "乙部", "reason": "移交"}
    r = client.post("/api/transfers/preview", json=body)
    assert r.status_code == (400 if state == "ad" else 200), r.text
    if state != "ad":
        r = client.post("/api/transfers", json=dict(body, expect=r.json()["expect"]))
        assert r.status_code == 200 and r.json()["changed"] == 1, r.text


def test_f3_bulk_edit(state, client):
    body = {"ids": [_first_id(client)], "owner": "隨便打", "set_owner": True}
    pv = client.post("/api/findings/bulk-overlay/preview", json=body).json()
    assert pv["will_change"] == (0 if state == "ad" else 1), pv
    if state != "ad":
        assert client.post("/api/findings/bulk-overlay", json=body).json()["changed"] == 1


def test_f3_single_edit(state, client):
    r = client.post("/api/findings/%d/overlay" % _first_id(client), json={"owner": "隨便打", "set_owner": True})
    assert r.status_code == (400 if state == "ad" else 200), r.text


# ── W25-F2：同一組拆成多列，台數合起來比 ──
GROUP_HEAD = "組別\tIP\t弱點編號\t申請書台數\t處理進度"


def test_f2_split_group_count_on_first_row_only(data):
    pv = _preview(data, T("1\t10.0.0.1-2\tp1\t4\t處理中", "1\t10.0.0.3-4\tp1\t\t處理中", head=GROUP_HEAD))
    assert not any(g["count_mismatch"] or g["blocked"] for g in pv["groups"]) and pv["can_apply"], pv["groups"]


def test_f2_split_group_real_mismatch_and_one_ack(data):
    text = T("1\t10.0.0.1-2\tp1\t5\t處理中", "1\t10.0.0.3-4\tp1\t\t處理中", head=GROUP_HEAD)
    pv = _preview(data, text)
    assert all(g["count_mismatch"] and "寫 5 台" in g["blocked"] and "是 4 台" in g["blocked"] for g in pv["groups"])
    assert not pv["can_apply"]
    pv = _preview(data, text, ack_count=[2])
    assert pv["can_apply"] and all(g["acked"] for g in pv["groups"])


def test_f2_split_group_different_counts_need_ack(data):
    text = T("1\t10.0.0.1-2\tp1\t\t處理中", "1\t10.0.0.3\tp1\t4\t處理中",
             "1\t10.0.0.4\tp1\t9\t處理中", head=GROUP_HEAD)
    pv = _preview(data, text)
    assert all(g["count_mismatch"] and "不一致（4、9）" in g["blocked"] for g in pv["groups"]) and not pv["can_apply"]
    assert _preview(data, text, ack_count=[3])["can_apply"]


def test_f2_rows_without_group_are_not_merged(data):
    pv = _preview(data, "IP\t弱點編號\t申請書台數\t處理進度\n10.0.0.1\tp1\t2\t處理中\n10.0.0.2\tp1\t\t處理中")
    assert pv["groups"][0]["count_mismatch"] and not pv["groups"][1]["count_mismatch"]


# ── W25-F4：檢核找到的 1 高 2 中 ──
def _import_audit(engine):
    with _fac(engine)() as s:
        return json.loads(s.query(AuditLog).filter(AuditLog.action == "table_import").one().detail)


def test_f4_h1_split_group_apply_after_ack(data, engine):
    text = T("1\t10.0.0.1-2\tp1\t5\t處理中", "1\t10.0.0.3-4\tp1\t\t處理中", head=GROUP_HEAD)
    res = _run(data, text, ack_count=[1])
    assert res["changed"] == 4 and res["batch_no"] and len(res["attach_ids"]) == 4
    d = _import_audit(engine)
    assert "台數不符已核對（以展開台數為準）：第1、2列（組別1）申請書5台／展開4台" in d["summary"]
    assert d["summary"].count("申請書5台") == 1 and len(d["rows"]) == 2


def test_f4_h1_single_row_audit_text(data, engine):
    _run(data, T("1\t10.0.0.1-4\tp1\t5\t處理中", head=GROUP_HEAD), ack_count=[1])
    assert "第1列 申請書5台／展開4台" in _import_audit(engine)["summary"]


def test_f4_h1_audit_text_fails_before_any_write(data, engine, monkeypatch):
    from webvuln import tableimport
    monkeypatch.setattr(tableimport, "acked_lines", lambda groups: 1 / 0, raising=False)
    text = T("10.0.0.2\tp1\t處理中")
    pv = _preview(data, text)
    with pytest.raises(ZeroDivisionError):
        _apply(data, text, pv)
    assert _state(engine)[("10.0.0.2", "p1")][2] == ""


def test_f4_h1_attach_listing_failure_keeps_audit_and_200(data, engine, monkeypatch):
    from webvuln import main as m
    text = T("10.0.0.2\tp1\t處理中")
    pv = _preview(data, text)
    real, calls = m._latest_rows, []

    def flaky(db):
        calls.append(1)
        if len(calls) > 1:   # 第一次是重算預覽，之後是寫完後找可掛附件的筆
            raise RuntimeError("boom")
        return real(db)
    monkeypatch.setattr(m, "_latest_rows", flaky)
    r = _apply(data, text, pv)
    assert r.status_code == 200 and r.json()["changed"] == 1 and r.json()["attach_ids"] == [], r.text
    assert len(_import_audit(engine)["rows"]) == 1


def test_f4_h1_failure_mid_write_still_leaves_audit(data, engine, monkeypatch):
    from webvuln import transfers
    text = T("10.0.0.3\tp1\t處理中\t\t\t", "10.0.0.2\tp1\t\t陳小美\t乙部\t組織調整", head=XFER_HEAD)
    pv = _preview(data, text)

    def boom(*a, **k):
        raise RuntimeError("boom")
    monkeypatch.setattr(transfers, "apply", boom)
    with pytest.raises(RuntimeError):
        _apply(data, text, pv)
    assert _state(engine)[("10.0.0.3", "p1")][2] == "處理中"   # 前半段已寫入
    d = _import_audit(engine)
    assert "中途出錯" in d["summary"] and len(d["rows"]) == 1


@pytest.mark.parametrize("rows, numbers", [
    (("1\t10.0.0.1-3\tp1\t4\t處理中", "1\t10.0.0.4\tp1\t9\t處理中"), "4、9"),   # A 撞號＋漏貼剛好抵銷
    (("1\t10.0.0.1-2\tp1\t3\t處理中", "1\t10.0.0.3\tp1\t2\t處理中"), "3、2"),   # B 各列填小計
])
def test_f4_m2_different_numbers_block(data, engine, rows, numbers):
    text = T(*rows, head=GROUP_HEAD)
    pv = _preview(data, text)
    assert all(g["count_mismatch"] and numbers in g["blocked"] for g in pv["groups"]) and not pv["can_apply"], pv["groups"]
    _run(data, text, ack_count=[1])
    assert "各列寫 %s" % numbers in _import_audit(engine)["summary"]


def test_f4_m2_same_subtotals_are_explained(data):
    pv = _preview(data, T("1\t10.0.0.1-2\tp1\t2\t處理中", "1\t10.0.0.3-4\tp1\t2\t處理中", head=GROUP_HEAD))
    assert not pv["can_apply"]
    assert all("多列都填了申請書台數（2、2），請確認是不是各列小計" in g["count_note"] for g in pv["groups"])


def test_f4_m3_hash_group_name_does_not_collide(data):
    head = "組別\tIP\t弱點編號\t申請書台數\t處理進度"
    pv = _preview(data, T("\t10.0.0.1\tp1\t2\t處理中", "#1\t10.0.0.2\tp1\t\t處理中", head=head))
    assert [g["count_mismatch"] for g in pv["groups"]] == [True, False]
    pv = _preview(data, T("\t10.0.0.1\tp1\t1\t處理中", "#1\t10.0.0.2\tp1\t1\t處理中", head=head))
    assert [g["count_mismatch"] for g in pv["groups"]] == [False, False]


# ── W25-F5：中途出錯的稽核只記真的寫進去的 ──
def _boom_on(monkeypatch, nth):
    """第 nth 次寫疊加層時出錯（批次修改與轉單都走這支）。回傳還原函式。"""
    from webvuln import cases
    real, calls = cases.set_overlay, []

    def flaky(*a, **k):
        calls.append(1)
        if len(calls) == nth:
            raise RuntimeError("boom")
        return real(*a, **k)
    monkeypatch.setattr(cases, "set_overlay", flaky)
    return lambda: monkeypatch.setattr(cases, "set_overlay", real)


def _fail_apply(client, text, **choices):
    pv = _preview(client, text, **choices)
    assert pv["can_apply"], pv["blockers"]
    with pytest.raises(RuntimeError):
        _apply(client, text, pv, **choices)


def _not_seen(pv):
    return pv["seen_before"] == [] and pv["old_warnings"] == [] and pv["can_apply"]


def test_f5_bulk_stage_second_item_fails(data, engine, monkeypatch):
    text = T("10.0.0.2\tp1\t處理中", "10.0.0.3\tp1\t處理中")
    restore = _boom_on(monkeypatch, 2)
    _fail_apply(data, text)
    d = _import_audit(engine)
    with _fac(engine)() as s:
        no = s.query(BatchEdit).one().id
    assert "寫入 1 筆、沒寫入 1 筆" in d["summary"] and "批次號 %d" % no in d["summary"], d
    assert len(d["rows"]) == 1 and len(d["attempted_rows"]) == 1
    with _fac(engine)() as s:
        assert s.query(AuditLog).filter(AuditLog.action == "table_import").one().target == "count:1"
    restore()
    pv = _preview(data, text)
    assert [x["row"] for x in pv["seen_before"]] == [1] and _not_seen(dict(pv, seen_before=[])), pv


def test_f5_transfer_stage_second_item_fails(data, engine, monkeypatch):
    text = T("10.0.0.2\tp1\t\t陳小美\t乙部\t組織調整", "10.0.0.3\tp1\t\t陳小美\t乙部\t組織調整", head=XFER_HEAD)
    restore = _boom_on(monkeypatch, 2)
    _fail_apply(data, text)
    d = _import_audit(engine)
    with _fac(engine)() as s:
        no = s.query(Transfer).one().id
    assert "寫入 1 筆、沒寫入 1 筆" in d["summary"] and "轉單號 %d" % no in d["summary"], d
    assert len(d["rows"]) == 1
    restore()
    assert _not_seen(dict(_preview(data, text), seen_before=[]))


def test_f5_first_item_fails_records_nothing_as_imported(data, engine, monkeypatch):
    text = T("1\t10.0.0.1-4\tp1\t5\t處理中", head=GROUP_HEAD)
    restore = _boom_on(monkeypatch, 1)
    _fail_apply(data, text, ack_count=[1])
    d = _import_audit(engine)
    assert "rows" not in d and len(d["attempted_rows"]) == 1
    assert "寫入 0 筆" in d["summary"] and "台數不符已核對" not in d["summary"] and "批次號" not in d["summary"], d
    restore()
    assert _not_seen(_preview(data, text, ack_count=[1]))


def test_f5_half_written_table_row_is_not_seen(data, engine, monkeypatch):
    """一列展開兩台、只寫進一台：這一列不算匯入過，重貼不能被擋。"""
    text = T("10.0.0.2-3\tp1\t處理中")
    restore = _boom_on(monkeypatch, 2)
    _fail_apply(data, text)
    d = _import_audit(engine)
    assert "寫入 1 筆、沒寫入 1 筆" in d["summary"] and "rows" not in d, d
    restore()
    assert _not_seen(_preview(data, text))


@pytest.mark.parametrize("inject", [False, True])
def test_f5_progress_is_optional_bulk_and_transfer(data, engine, monkeypatch, inject):
    """其他呼叫者（批次修改、整批轉單）不帶 progress；帶不帶結果都一樣，帶了就記到實際寫入的。"""
    from webvuln import main as m, transfers
    seen, passed = {}, []

    def spy(name, real):
        def wrapped(*a, **k):
            passed.append("progress" in k)
            if inject:
                k["progress"] = seen.setdefault(name, {})
            return real(*a, **k)
        return wrapped
    monkeypatch.setattr(m, "_run_bulk", spy("bulk", m._run_bulk))
    monkeypatch.setattr(transfers, "apply", spy("xfer", transfers.apply))
    ids = sorted(f["id"] for f in data.get("/api/findings").json() if f["host"] in ("10.0.0.2", "10.0.0.3"))
    r = data.post("/api/findings/bulk-overlay", json={"ids": ids, "set_progress": True, "progress": "處理中"}).json()
    assert (r["changed"], r["failed"]) == (2, []) and r["batch_no"]
    body = {"ids": ids, "owner": "陳小美", "department": "乙部", "reason": "組織調整"}
    pv = data.post("/api/transfers/preview", json=body).json()
    x = data.post("/api/transfers", json=dict(body, expect=pv["expect"])).json()
    assert (x["changed"], x["failed"]) == (2, []) and x["transfer_no"]
    assert passed == [False, False]
    if inject:
        assert seen["bulk"] == {"done_ids": ids, "changed": 2, "batch_no": r["batch_no"]}
        assert seen["xfer"] == {"done_ids": ids, "changed": 2, "transfer_nos": [x["transfer_no"]]}


def test_f2_ai_prompt_new_rules():
    shipped = (_APP / "frontend" / "config" / "ai_table_prompt.txt").read_text(encoding="utf-8")
    for s in ("同一組拆成多列時，申請書台數只寫在第一列，其他列留空", "沒寫年份一律留空", "「那台」「這台」不算台數"):
        assert s in shipped
    assert "「6 月底」這類填該月最後一天；沒寫年份、或只有" not in shipped


# ── W25-F2：疊層開窗要清掉登入窗留下的寬度 ──
_MODAL_JS = r"""
const fs = require('fs');
function node() {
  const cls = new Set(), n = { style: {}, children: [], textContent: '', innerHTML: '',
    classList: { add: c => cls.add(c), remove: c => cls.delete(c), contains: c => cls.has(c),
                 toggle: (c, v) => v ? cls.add(c) : cls.delete(c) },
    get firstChild() { return this.children[0] || null; },
    appendChild(c) { if (c.frag) { while (c.children.length) this.children.push(c.children.shift()); }
      else { const i = this.children.indexOf(c); if (i >= 0) this.children.splice(i, 1); this.children.push(c); } return c; },
    addEventListener() {}, setAttribute() {}, querySelector() { return null; } };
  Object.defineProperty(n, 'innerHTML', { get: () => '', set: () => { n.children.length = 0; } });
  return n;
}
function moving(el) { const a = el.appendChild.bind(el); return a; }
const modal = node(), overlay = node(), els = { 'modal-overlay': overlay, 'modal-title': node(), 'modal-body': node(), 'modal-footer': node() };
overlay.querySelector = () => modal;
global.document = { body: node(), getElementById: id => els[id] || null, addEventListener() {}, createElement: node,
  createDocumentFragment: () => { const f = node(); f.frag = true;
    f.appendChild = c => { for (const k of ['modal-body', 'modal-footer']) { const a = els[k].children, i = a.indexOf(c); if (i >= 0) a.splice(i, 1); } f.children.push(c); return c; };
    return f; } };
global.window = global;
global.addEventListener = () => {};   // ui-common.js 掛列印浮水印（W23）
eval(fs.readFileSync(process.argv[1], 'utf8'));
const UI = global.UI, out = [];
UI.openModal('登入', node(), { narrow: true }); out.push(modal.style.maxWidth); UI.closeModal();
UI.openModal('貼上申請表', node(), { stack: true, wide: true }); out.push(modal.style.maxWidth); UI.closeModal();
UI.openModal('窄', node(), { narrow: true });
UI.openModal('上層', node(), { stack: true, wide: true }); out.push(modal.style.maxWidth); UI.closeModal(); out.push(modal.style.maxWidth);
console.log(JSON.stringify(out));
"""


def test_f2_stacked_modal_does_not_keep_login_width():
    import json
    import shutil
    import subprocess
    node = shutil.which("node")
    if not node:
        pytest.skip("沒有 node")
    r = subprocess.run([node, "-e", _MODAL_JS, str(_APP / "frontend" / "js" / "ui-common.js")],
                       capture_output=True, text=True, encoding="utf-8", timeout=30)
    assert r.returncode == 0, r.stderr
    assert json.loads(r.stdout) == ["420px", "", "", "420px"]


# ── W25-F6：沒拋錯的部分套用、被擋的列要講清楚 ──
def _touch_before(monkeypatch, engine, nth, ip):
    """第 nth 次拿寫入鎖之前，別人先改了 ip 那一筆（套用會跳過它，不拋錯）。回傳還原函式。"""
    from webvuln import batchedit, cases
    real, calls = batchedit.lock_for_write, []

    def flaky(db):
        calls.append(1)
        if len(calls) == nth:
            with _fac(engine)() as s:
                fid = s.query(Finding).filter(Finding.host == ip, Finding.plugin_id == "p1").one().id
                cases.set_overlay(s, fid, {"note": "別人改的"})
        return real(db)
    monkeypatch.setattr(batchedit, "lock_for_write", flaky)
    return lambda: monkeypatch.setattr(batchedit, "lock_for_write", real)


@pytest.mark.parametrize("text", [
    T("10.0.0.2-3\tp1\t處理中"),
    T("10.0.0.2-3\tp1\t\t陳小美\t乙部\t組織調整", head="IP\t弱點編號\t處理進度\t負責人\t部門\t原因"),
], ids=["bulk", "transfer"])
def test_f6_skipped_item_row_is_not_seen(data, engine, monkeypatch, text):
    restore = _touch_before(monkeypatch, engine, 2, "10.0.0.3")
    res = _run(data, text)
    assert res["changed"] == 1 and len(res["failed"]) == 1, res
    d = _import_audit(engine)
    assert d.get("partial") is True and "rows" not in d and len(d["attempted_rows"]) == 1, d
    assert "aborted" not in d and "寫入 1 筆、沒寫入 1 筆" in d["summary"]
    restore()
    pv = _preview(data, text)
    assert _not_seen(pv) and pv["totals"]["will_change"] == 1, pv
    assert res["failed"][0]["row"] == 1


def test_f6_only_fully_written_rows_are_recorded(data, engine, monkeypatch):
    text = T("10.0.0.1\tp1\t處理中", "10.0.0.2-3\tp1\t要申請展延")
    _touch_before(monkeypatch, engine, 3, "10.0.0.3")
    assert _run(data, text)["changed"] == 2
    d = _import_audit(engine)
    assert d.get("partial") is True and len(d["rows"]) == 1 and len(d["attempted_rows"]) == 1, d


def test_f6_full_apply_is_not_marked_partial(data, engine):
    res = _run(data, T("10.0.0.2-3\tp1\t處理中"))
    d = _import_audit(engine)
    assert "partial" not in d and "attempted_rows" not in d and len(d["rows"]) == 1
    assert res["blocked"] == [] and res["message"] == ""


def test_f6_all_rows_paused_says_blocked(data, engine):
    text = T("10.0.0.1-2\tp1\t3\t處理中", head=GROUP_HEAD.replace("組別\t", ""))
    r = _apply(data, text, _preview(data, text))
    assert r.status_code == 200, r.text
    res = r.json()
    assert res["changed"] == 0 and "第 1 列被擋（台數不符" in res["message"] and "沒有寫入" in res["message"], res
    assert "沒有差異" not in res["message"]
    assert [b["row"] for b in res["blocked"]] == [1]
    assert _state(engine)[("10.0.0.1", "p1")][2] == ""


def test_f6_paused_row_reported_beside_written_row(data, engine):
    res = _run(data, T("10.0.0.2\tp1\t\t處理中", "10.0.0.3\tp1\t9\t處理中", head=GROUP_HEAD.replace("組別\t", "")))
    assert res["changed"] == 1
    assert len(res["blocked"]) == 1 and res["blocked"][0]["message"].startswith("第 2 列被擋（台數不符")


def test_f6_item_error_is_reported_with_row(data, engine):
    text = T("10.0.0.2\tp1\t\t陳小美\t乙部\t", head="IP\t弱點編號\t處理進度\t負責人\t部門\t原因")
    r = _apply(data, text, _preview(data, text))
    assert r.status_code == 200, r.text
    res = r.json()
    assert "第 1 列有 1 筆被擋（轉單原因必填" in res["message"], res
    assert _state(engine)[("10.0.0.2", "p1")][:2] == ("王大明", "甲部")


def test_f6_unchanged_only_keeps_old_message(data):
    _run(data, T("10.0.0.2\tp1\t處理中"))
    text = T("10.0.0.2\tp1\t處理中")
    res = _apply(data, text, _preview(data, text)).json()
    assert res["message"] == "沒有差異，這次沒有寫入任何資料" and res["blocked"] == []


# ── W25-F7：預覽時就被擋的筆，整列不算匯入過；改派他列的不算被擋 ──
F7_HEAD = "IP\t弱點編號\t處理進度\t負責人\t部門\t原因"


def _login(client, engine, monkeypatch, name, role, display, dept):
    cred = _user(engine, name, role, display, dept)
    monkeypatch.setattr(config, "NO_AUTH", False)
    assert client.post("/api/login", json=cred).status_code == 200


def _allow_personal_paste(monkeypatch):
    """W80 起一般使用者整個不能用貼表（test_w80_personal 驗）；這幾條驗的是貼表本身逐列的權限判斷，先拿掉那道擋。"""
    from webvuln import main as m
    monkeypatch.setattr(m, "_PERSONAL_BLOCKED", re.compile(r"(?!)"))


def _f7_first_user_then_window(client, engine, monkeypatch, second_dept):
    """一列兩台：王大明只寫得進第一台，第二台被擋；之後甲部窗口重貼同一份要能補寫。回傳第一次的套用結果。"""
    _allow_personal_paste(monkeypatch)
    _import(client, [_row("10.0.1.1", owner="陳小美", dept="乙部"), _row("10.0.1.2", **second_dept)])
    _people(engine)
    text = T("10.0.1.1-2\tp1\t處理中\t陳小美\t乙部\t移交", head=F7_HEAD)
    _login(client, engine, monkeypatch, "u_f7", "user", "陳小美", "乙部")
    res = _run(client, text)
    assert res["changed"] == 1 and [b["row"] for b in res["blocked"]] == [1], res
    d = _import_audit(engine)
    assert d.get("partial") is True and "rows" not in d and len(d["attempted_rows"]) == 1, d
    assert client.post("/api/logout").status_code == 200
    _login(client, engine, monkeypatch, "win_f7", "dept_admin", "甲窗口", "甲部")
    pv = _preview(client, text)
    assert _not_seen(pv) and pv["totals"]["will_change"] == 1, pv
    assert _apply(client, text, pv).json()["changed"] == 1
    return res


def test_f7_cross_department_item_blocked_then_window_repastes(client, engine, monkeypatch):
    res = _f7_first_user_then_window(client, engine, monkeypatch, {"dept": "甲部", "owner": "陳小美"})
    assert "轉單限" in res["blocked"][0]["message"], res


def test_f7_no_permission_item_blocked_then_window_repastes(client, engine, monkeypatch):
    res = _f7_first_user_then_window(client, engine, monkeypatch, {"dept": "甲部", "owner": "王大明"})
    assert "沒有權限" in res["blocked"][0]["message"], res


def _f7_conflict(pick):
    """第 1 列正常、第 2 列同一筆轉單漏原因、第 3 列正常；衝突筆選 pick。"""
    return T("10.0.0.2\tp1\t處理中\t\t\t", "10.0.0.2\tp1\t\t陳小美\t乙部\t", "10.0.0.3\tp1\t處理中\t\t\t", head=F7_HEAD)


@pytest.mark.parametrize("pick, changed, rows", [(1, 2, 2), (0, 1, 1)], ids=["pick-row-1", "pick-none"])
def test_f7_reassigned_conflict_is_not_blocked(data, engine, pick, changed, rows):
    text = _f7_conflict(pick)
    fid = str(_items(_preview(data, text))[0]["id"])
    res = _run(data, text, assign={fid: pick})
    assert res["changed"] == changed and res["blocked"] == [], res
    d = _import_audit(engine)
    assert "partial" not in d and "attempted_rows" not in d and len(d["rows"]) == rows, d


def test_f7_conflict_with_both_rows_in_error_reports_both(data, engine):
    text = T("10.0.0.2\tp1\t\t陳小美\t乙部\t", "10.0.0.2\tp1\t處理中\t陳小美\t乙部\t", "10.0.0.3\tp1\t處理中\t\t\t",
             head=F7_HEAD)
    res = _run(data, text)
    assert res["changed"] == 1 and [b["row"] for b in res["blocked"]] == [1, 2], res
    d = _import_audit(engine)
    assert d.get("partial") is True and len(d["rows"]) == 1 and len(d["attempted_rows"]) == 2, d


def test_f7_preview_does_not_leak_internal_fields(data):
    assert not [k for k in _preview(data, T("10.0.0.2\tp1\t處理中")) if k.startswith("_")]
