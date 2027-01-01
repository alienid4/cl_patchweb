"""W24 批次修改補安全：IP 區間／弱點編號、備註附加、預檢、批次紀錄與整批復原、22 台案例。"""
from __future__ import annotations

import datetime as dt
import json
import shutil
import subprocess
from pathlib import Path

import pytest
from sqlalchemy.orm import Session, sessionmaker

from sqlalchemy.exc import OperationalError

from webvuln import batchedit, cases, config, query, security
from webvuln.models import Attachment, AuditLog, BatchEdit, BatchEditItem, Case, Finding

_JS = Path(__file__).resolve().parents[1] / "frontend" / "js" / "iprange.js"
# 今天一律在用到的當下才取：載入時就固定的話，跨過午夜會跟程式執行時的日期對不上
def _today():
    return dt.date.today().isoformat()


def _node(expr: str, data) -> object:
    node = shutil.which("node")
    if not node:
        pytest.skip("這台沒有 node，搜尋比對（前端）不在此驗")
    code = ("const S=require(%s);const d=JSON.parse(require('fs').readFileSync(0,'utf8'));"
            "process.stdout.write(JSON.stringify(%s));" % (json.dumps(str(_JS)), expr))
    r = subprocess.run([node, "-e", code], input=json.dumps(data), capture_output=True, encoding="utf-8")
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)


def _parse(text):
    return _node("S.parse(d)", text)


# ── 搜尋：IP 區間 ──
@pytest.mark.parametrize("text", [
    "10.1.2.111-116", "10.1.2.111~116", "10.1.2.111-10.1.2.116", "10.1.2.111～116",
    "10.1.2.111－116", "10.1.2.111 - 116", "10.1.2.111 ～ 10.1.2.116", "１０.１.２.１１１－１１６",
    "10.1.2.111–116",
])
def test_range_forms(text):
    p = _parse(text)
    assert p["ips"] == ["10.1.2.%d" % i for i in range(111, 117)]
    assert p["errors"] == [] and p["words"] == []


@pytest.mark.parametrize("text", [
    "10.1.2.116-111", "10.1.2.250-260", "10.1.2.300", "10.1.2.1-10.1.3.5", "10.1.2.1-10.1.2", "10.1.2.1-abc",
])
def test_range_errors_match_nothing(text):
    p = _parse(text)
    assert p["ips"] == [] and p["words"] == [] and len(p["errors"]) == 1
    # 全部寫錯 → 一筆都不能符合（否則全選會選到全部）
    row = {"host": "10.1.2.1", "plugin_id": "p"}
    assert _node("S.match(d[0],S.parse(d[1]),[],'10.1.2.1')", [row, text])["ok"] is False


def test_multi_line_paste_and_words():
    p = _parse("10.1.2.1\n10.1.2.3-4, 王大明 10.1.2.1")
    assert p["ips"] == ["10.1.2.1", "10.1.2.3", "10.1.2.4"] and p["words"] == ["王大明"]


def test_ip_and_plugin_intersection_words_or():
    rows = [{"host": "10.1.2.1", "plugin_id": "111"}, {"host": "10.1.2.1", "plugin_id": "222"},
            {"host": "10.1.2.2:443", "plugin_id": "111"}, {"host": "10.1.2.22", "plugin_id": "111"}]
    got = _node("d[0].map(r=>S.match(r,S.parse(d[1]),S.parsePlugins(d[2]),'').ok)", [rows, "10.1.2.1-2", "111"])
    assert got == [True, False, True, False]
    assert _node("d.map(r=>S.match(r,S.parse(''),['222'],'').ok)", rows) == [False, True, False, False]
    assert _node("S.hostCount(d)", rows) == 3


# ── 共用 ──
def _row(ip, plugin="p1", owner="王大明", dept="甲部", **kw):
    return dict({"host": ip, "plugin_id": plugin, "sheet_key": "s", "owner": owner, "department": dept,
                 "remediation_due": "2026-04-01", "close_status": "未結案"}, **kw)


def _import(client, rows):
    r = client.post("/api/import", json={"findings": rows})
    assert r.status_code == 200, r.text


def _find(client):
    return sorted(client.get("/api/findings").json(), key=lambda f: (f["host"], f["plugin_id"]))


def _ids(client):
    return [f["id"] for f in _find(client)]


def _db(engine):
    return sessionmaker(bind=engine, expire_on_commit=False, class_=Session)()


def _case(engine, host):
    with _db(engine) as s:
        c = s.query(Case).filter(Case.host == host).one()
        return {k: getattr(c, k) for k in (
            "owner_override", "department_override", "owner_excel", "department_excel", "department",
            "track_note", "target_date", "status", "status_changed_at", "confirm_by", "confirm_date", "confirm_basis")}


def _bulk(client, ids, **body):
    r = client.post("/api/findings/bulk-overlay", json=dict({"ids": ids}, **body))
    assert r.status_code == 200, r.text
    return r.json()


def _preview(client, ids, **body):
    r = client.post("/api/findings/bulk-overlay/preview", json=dict({"ids": ids}, **body))
    assert r.status_code == 200, r.text
    return r.json()


def _undo(client, no):
    r = client.post("/api/batch-edits/%d/undo" % no)
    assert r.status_code == 200, r.text
    return r.json()


def _note(client, host):
    return next(f["track_note"] for f in _find(client) if f["host"] == host)


# ── 備註：附加／取代／不重複 ──
def test_merge_note():
    d = dt.date(2026, 12, 29)
    assert batchedit.merge_note(None, "甲", d) == "2026-12-29 甲"
    assert batchedit.merge_note("舊的", "甲", d) == "舊的\n2026-12-29 甲"
    assert batchedit.merge_note("舊的\n2026-12-20 甲", "甲", d) == "舊的\n2026-12-20 甲"
    assert batchedit.merge_note("甲", "甲", d) == "甲"
    # 只是剛好包含不算同一段
    assert batchedit.merge_note("2026-12-20 已送資安二次", "已送資安", d).endswith("2026-12-29 已送資安")
    assert batchedit.merge_note("2026-12-20 甲\n乙", "甲\n乙", d) == "2026-12-20 甲\n乙"
    assert batchedit.merge_note("舊", "  ", d) == "舊"


def test_bulk_note_append_replace(client):
    _import(client, [_row("h1"), _row("h2")])
    ids = _ids(client)
    _bulk(client, ids[:1], set_note=True, note="原本的")
    _bulk(client, ids, set_note=True, note="已送資安")
    assert _note(client, "h1") == "%s 原本的\n%s 已送資安" % (_today(), _today())
    assert _note(client, "h2") == "%s 已送資安" % _today()
    again = _bulk(client, ids, set_note=True, note="已送資安")
    assert again["changed"] == 0 and again["unchanged"] == 2 and again["batch_no"] is None
    empty = _bulk(client, ids, set_note=True, note="")        # 附加空字串＝不改
    assert empty["changed"] == 0 and _note(client, "h2").endswith("已送資安")
    _bulk(client, ids, set_note=True, note="全換", note_mode="replace")
    assert _note(client, "h1") == "全換"
    assert client.post("/api/findings/bulk-overlay",
                       json={"ids": ids, "set_note": True, "note": "x", "note_mode": "?"}).status_code == 400


# ── 預檢 ──
def test_preview_writes_nothing(client, engine):
    _import(client, [_row("h1"), _row("h2")])
    ids = _ids(client)
    p = _preview(client, ids + [999999], set_progress=True, progress="等複掃", set_owner=True, owner="李小華",
                 set_note=True, note="測")
    assert p["will_change"] == 2 and p["missing"] == 1 and p["hosts"] == 2 and p["no_permission"] == 0
    assert {"label": "負責人", "old": "王大明", "new": "李小華", "count": 2} in p["summary"]
    assert {"label": "處理進度", "old": "（無）", "new": "結案申請中", "count": 2} in p["summary"]
    assert set(p["expect"]) == {str(i) for i in ids}
    f = _find(client)
    assert all(x["owner"] == "王大明" and not x["progress"] and not x["track_note"] for x in f)
    with _db(engine) as s:
        assert s.query(BatchEdit).count() == 0
        assert s.query(AuditLog).filter(AuditLog.action.in_(("set_overlay", "bulk_overlay"))).count() == 0
        assert all(c.owner_override is None for c in s.query(Case).all())


def test_changed_after_preview_is_blocked(client, engine):
    _import(client, [_row("h1"), _row("h2")])
    ids = _ids(client)
    body = {"set_progress": True, "progress": "處理中"}
    expect = _preview(client, ids, **body)["expect"]
    assert client.post("/api/findings/%d/overlay" % ids[1], json={"set_note": True, "note": "別人改的"}).status_code == 200
    r = client.post("/api/findings/bulk-overlay", json=dict(body, ids=ids, expect=expect))
    assert r.status_code == 409 and "h2" in r.json()["detail"]
    assert all(not f["progress"] for f in _find(client))      # 一筆都沒套
    expect = _preview(client, ids, **body)["expect"]
    assert _bulk(client, ids, expect=expect, **body)["changed"] == 2


def test_over_limit_says_so(client):
    _import(client, [_row("h1")])
    ids = list(range(1, 1002))
    for url in ("/api/findings/bulk-overlay", "/api/findings/bulk-overlay/preview"):
        r = client.post(url, json={"ids": ids, "set_progress": True, "progress": "處理中"})
        assert r.status_code == 400 and "1001" in r.json()["detail"] and "1000" in r.json()["detail"]
    r = client.post("/api/attachments/bulk?name=a.pdf&ids=" + ",".join(map(str, ids)), content=b"x")
    assert r.status_code == 400 and "1001" in r.json()["detail"]
    assert all(not f["progress"] for f in _find(client))


# ── 權限 ──
def _users(engine):
    with _db(engine) as s:
        security.create_user(s, "u_wang", "pw12345", role="user", display_name="王大明")
        security.create_user(s, "u_li", "pw12345", role="user", display_name="李小華")
        security.create_user(s, "boss", "pw12345", role="super_admin", display_name="管理員")


def _login(client, name):
    client.cookies.clear()
    assert client.post("/api/login", json={"username": name, "password": "pw12345"}).status_code == 200


def test_permissions_preview_apply_undo(client, engine, monkeypatch):
    _import(client, [_row("h1"), _row("h2", owner="李小華")])
    ids = _ids(client)
    _users(engine)
    monkeypatch.setattr(config, "NO_AUTH", False)
    assert client.post("/api/findings/bulk-overlay/preview",
                       json={"ids": ids, "set_progress": True, "progress": "處理中"}).status_code == 401
    _login(client, "u_wang")
    p = _preview(client, ids, set_progress=True, progress="處理中")
    assert p["will_change"] == 1 and p["no_permission"] == 1 and [x["host"] for x in p["items"]] == ["h1"]
    j = _bulk(client, ids, set_progress=True, progress="處理中")
    assert j["changed"] == 1 and len(j["skipped"]) == 1
    no = j["batch_no"]
    _login(client, "u_li")                                    # 別人的批次：看不到、不能復原
    assert client.get("/api/batch-edits").json()["items"] == []
    assert client.get("/api/batch-edits/%d" % no).status_code == 403
    assert client.post("/api/batch-edits/%d/undo" % no).status_code == 403
    _login(client, "boss")
    assert [b["no"] for b in client.get("/api/batch-edits").json()["items"]] == [no]
    assert _undo(client, no)["reverted"] == 1


def test_undo_still_checks_row_scope(client, engine, monkeypatch):
    """本人改完備註、管理員再把那筆換給別人：已不在本人範圍，本人復原不了，管理員可以。"""
    _import(client, [_row("h1")])
    _users(engine)
    monkeypatch.setattr(config, "NO_AUTH", False)
    _login(client, "u_wang")
    ids = _findings_all(engine)
    no = _bulk(client, ids, set_note=True, note="本人備註")["batch_no"]
    _login(client, "boss")
    assert client.post("/api/findings/%d/overlay" % ids[0], json={"set_owner": True, "owner": "李小華"}).status_code == 200
    _login(client, "u_wang")
    r = _undo(client, no)
    assert r["reverted"] == 0 and r["kept"][0]["reason"] == "沒有權限"
    _login(client, "boss")
    assert _undo(client, no)["reverted"] == 1
    assert not _case(engine, "h1")["track_note"]


def _findings_all(engine):
    with _db(engine) as s:
        return [f.id for f in s.query(Finding).all()]


# ── 整批復原 ──
@pytest.mark.usefixtures("legacy_cross_dept")
def test_full_undo_restores_everything(client, engine):
    _import(client, [_row("h1"), _row("h2", owner="陳甲", dept="乙部")])
    ids = _ids(client)
    ev = {"confirm_by": "資安 A", "confirm_date": "2026-01-02", "confirm_basis": "email"}
    _bulk(client, ids[:1], set_progress=True, progress="資安已確認結案", set_note=True, note="舊備註",
          set_target=True, target_date="2026-02-01", **ev)
    before = {h: _case(engine, h) for h in ("h1", "h2")}
    rows = [(f["owner"], f["department"], f["progress"], f["track_note"], f["target_date"]) for f in _find(client)]

    no = _bulk(client, ids, set_progress=True, progress="處理中", set_note=True, note="新的", set_target=True,
               target_date="2026-03-01", set_owner=True, owner="李小華", set_department=True, department="丙部")["batch_no"]
    d = client.get("/api/batch-edits/%d" % no).json()
    assert d["count"] == 2 and d["hosts"] == 2 and d["status"] == "未復原" and d["items"][0]["seq"] == 1
    r = _undo(client, no)
    assert r == {"no": no, "reverted": 2, "kept": []}
    assert [(f["owner"], f["department"], f["progress"], f["track_note"], f["target_date"]) for f in _find(client)] == rows
    for h in ("h1", "h2"):
        after = _case(engine, h)
        for k in ("owner_override", "department_override", "track_note", "target_date", "status",
                  "status_changed_at", "confirm_by", "confirm_date", "confirm_basis"):
            assert after[k] == before[h][k], (h, k)
    assert _case(engine, "h2")["owner_excel"] == "陳甲" and _case(engine, "h2")["department_excel"] == "乙部"
    assert client.get("/api/batch-edits/%d" % no).json()["status"] == "已復原"
    assert _undo(client, no)["reverted"] == 0                  # 再按一次不會重做
    with _db(engine) as s:
        assert s.query(AuditLog).filter(AuditLog.action == "bulk_undo").count() == 1   # 第二次沒做事、不留紀錄
        assert s.query(AuditLog).filter(AuditLog.action == "set_overlay",
                                        AuditLog.detail.like("%batch_undo%")).count() == 2
    acts = client.get("/api/my-activity").json()["items"]
    assert any(a["action_label"] == "復原批次修改" for a in acts)


def test_partial_undo_keeps_later_edits(client, engine):
    _import(client, [_row("h1"), _row("h2"), _row("h3")])
    ids = _ids(client)
    no = _bulk(client, ids, set_progress=True, progress="處理中")["batch_no"]
    client.post("/api/findings/%d/overlay" % ids[1], json={"set_progress": True, "progress": "要申請例外"})
    client.post("/api/findings/%d/overlay" % ids[2], json={"set_note": True, "note": "後來加的"})   # 沒碰到進度
    r = _undo(client, no)
    assert r["reverted"] == 2 and [k["host"] for k in r["kept"]] == ["h2"] and "處理進度" in r["kept"][0]["reason"]
    f = {x["host"]: x for x in _find(client)}
    assert not f["h1"]["progress"] and f["h2"]["progress"] == "要申請例外"
    assert not f["h3"]["progress"] and f["h3"]["track_note"] == "後來加的"
    assert client.get("/api/batch-edits/%d" % no).json()["status"] == "部分復原"


def test_stacked_batches_undo_in_reverse(client):
    _import(client, [_row("h1")])
    ids = _ids(client)
    a = _bulk(client, ids, set_progress=True, progress="處理中")["batch_no"]
    b = _bulk(client, ids, set_progress=True, progress="等複掃")["batch_no"]
    assert _undo(client, a)["reverted"] == 0                   # 後面又改過
    assert _undo(client, b)["reverted"] == 1
    assert _undo(client, a)["reverted"] == 1
    assert not _find(client)[0]["progress"]


@pytest.mark.usefixtures("legacy_cross_dept")
def test_reimport_keeps_overlay_and_undo_uses_new_excel_value(client, engine):
    _import(client, [_row("h1")])
    no = _bulk(client, _ids(client), set_owner=True, owner="李小華", set_department=True, department="丙部",
               set_note=True, note="備註", set_progress=True, progress="處理中")["batch_no"]
    _import(client, [_row("h1", owner="新承辦", dept="新部門")])     # Excel 換人了
    f = _find(client)[0]
    # W32-E：來源換了新名字 → 負責人與當初一起指定的部門跟著來源；其他欄位不動
    assert (f["owner"], f["department"], f["progress"]) == ("新承辦", "新部門", "處理中") and f["track_note"].endswith("備註")
    assert _undo(client, no)["reverted"] == 1
    f = _find(client)[0]
    assert (f["owner"], f["department"], f["progress"], f["track_note"]) == ("新承辦", "新部門", "", None)
    c = _case(engine, "h1")
    assert c["owner_override"] is None and c["department"] == "新部門" and c["owner_excel"] == "新承辦"
    _import(client, [_row("h1", owner="新承辦", dept="新部門")])     # 再匯一次仍是 Excel 值
    assert _find(client)[0]["owner"] == "新承辦"


def test_undo_restores_previous_override_after_clear(client, engine):
    _import(client, [_row("h1")])
    ids = _ids(client)
    _bulk(client, ids, set_owner=True, owner="李小華")
    no = _bulk(client, ids, set_owner=True, owner="")["batch_no"]
    assert _find(client)[0]["owner"] == "王大明"
    _import(client, [_row("h1", owner="新承辦")])
    assert _undo(client, no)["reverted"] == 1
    assert _find(client)[0]["owner"] == "李小華"
    assert _case(engine, "h1")["owner_excel"] == "新承辦"


def test_undo_skips_rows_gone_from_latest_and_transferred(client, monkeypatch):
    _import(client, [_row("h1"), _row("h2")])
    no = _bulk(client, _ids(client), set_progress=True, progress="處理中")["batch_no"]
    _import(client, [_row("h1")])
    monkeypatch.setattr(batchedit, "_is_transferred", lambda db, item: True)
    r = _undo(client, no)
    assert r["reverted"] == 0 and {k["reason"] for k in r["kept"]} == {"已轉單，要用轉單收回", "已不在最新一批資料裡"}


def test_attachment_undo_unlinks_keeps_file(client, engine, tmp_path, monkeypatch):
    monkeypatch.setattr(config, "UPLOAD_DIR", tmp_path / "up")
    _import(client, [_row("h1"), _row("h2")])
    ids = _ids(client)
    client.post("/api/findings/%d/attachments?name=old.pdf" % ids[0], content=b"same")   # 原本就有的
    r = client.post("/api/attachments/bulk?name=WBS.pdf&kind=WBS&ids=%d,%d" % tuple(ids), content=b"same")
    no = r.json()["batch_no"]
    assert client.get("/api/batch-edits/%d" % no).json()["items"][1]["changes"][0]["new"] == "WBS.pdf"
    assert _undo(client, no)["reverted"] == 2
    with _db(engine) as s:
        assert [a.orig_name for a in s.query(Attachment).all()] == ["old.pdf"]
    assert len(list((tmp_path / "up").iterdir())) == 1       # 實體檔還在

    r = client.post("/api/attachments/bulk?name=x.pdf&ids=%d" % ids[1], content=b"other")
    with _db(engine) as s:
        att = s.query(Attachment).filter(Attachment.orig_name == "x.pdf").one().id
    assert client.delete("/api/attachments/%d" % att).status_code == 200
    k = _undo(client, r.json()["batch_no"])["kept"]
    assert k[0]["reason"] == "這份佐證已經被刪除"


# ── 22 台案例（申請書寫 21 台）──
def test_22_hosts_case(client):
    groups = [("10.9.1.", 11, 6), ("10.9.2.", 111, 4), ("10.9.3.", 5, 1), ("10.9.4.", 8, 1),
              ("10.9.5.", 20, 2), ("10.9.6.", 101, 6), ("10.9.7.", 7, 1), ("10.9.8.", 9, 1)]
    ips = [p + str(a + i) for p, a, n in groups for i in range(n)]
    assert len(ips) == 22
    _import(client, [_row(ip, "100") for ip in ips] + [_row(ip, "999") for ip in ips]   # 同主機不在申請範圍
            + [_row("10.9.1.200", "100")])                                            # 同弱點、不在名單的主機
    query_text = "\n".join("%s%d%s" % (p, a, "-%d" % (a + n - 1) if n > 1 else "") for p, a, n in groups)
    p = _parse(query_text)
    assert len(p["ips"]) == 22 and not p["errors"]                       # 畫面「展開後 22 台」
    rows = client.get("/api/findings").json()
    ok = _node("d[0].map(r=>S.match(r,S.parse(d[1]),['100'],'').ok)", [rows, query_text])
    picked = [r for r, m in zip(rows, ok) if m]
    assert len(picked) == 22 and _node("S.hostCount(d)", picked) == 22   # 命中 22 台（不是 21）

    def others():
        return {f["id"]: (f["owner"], f["department"], f["progress"], f["track_note"], f["target_date"])
                for f in client.get("/api/findings").json() if f["id"] not in {r["id"] for r in picked}}
    before = others()
    assert len(before) == 23
    ids = [r["id"] for r in picked]
    body = {"set_progress": True, "progress": "要申請例外", "set_note": True, "note": "例外申請（申請書 21 台）"}
    pv = _preview(client, ids, **body)
    assert pv["hosts"] == 22 and pv["will_change"] == 22
    j = _bulk(client, ids, expect=pv["expect"], **body)
    assert j["changed"] == 22 and j["hosts"] == 22
    d = client.get("/api/batch-edits/%d" % j["batch_no"]).json()
    assert d["count"] == 22 and d["hosts"] == 22
    print("\n22 台案例：展開 %d 台、命中 %d 筆、預檢 %d 台、套用 %d 筆／%d 台、其他 %d 筆不變" % (
        len(p["ips"]), len(picked), pv["hosts"], j["changed"], j["hosts"], len(before)))
    assert others() == before


# ── 獨立檢查第 1 輪（W24-修1）──
def _xrow(ip, owner="王大明", dept="甲部", plugin="p1"):
    """帶原始欄位的列（真實前端一定帶 raw 與欄序）。"""
    return _row(ip, plugin, owner or None, dept, raw={"部門": dept, "負責人": owner, "Host": ip})


def _ximport(client, rows):
    r = client.post("/api/import", json={"findings": rows, "sheet_columns": {"s": ["部門", "負責人", "Host"]}})
    assert r.status_code == 200, r.text


# M1：Excel 後來改成跟批次同值，復原要回「最新 Excel 寫的值」，不是舊的
@pytest.mark.usefixtures("legacy_cross_dept")
@pytest.mark.parametrize("start", ["王大明", ""])
def test_excel_caught_up_then_undo(client, engine, start):
    _ximport(client, [_xrow("h1", start)])
    no = _bulk(client, _ids(client), set_owner=True, owner="李小華", set_department=True, department="丙部")["batch_no"]
    _ximport(client, [_xrow("h1", "李小華", "丙部")])          # 資安 Excel 已改成一樣
    assert _undo(client, no)["reverted"] == 1
    f = _find(client)[0]
    assert (f["owner"], f["department"]) == ("李小華", "丙部")
    c = _case(engine, "h1")
    assert c["owner_override"] is None and c["owner_excel"] == "李小華" and c["department"] == "丙部"
    _ximport(client, [_xrow("h1", "李小華", "丙部")])
    assert _find(client)[0]["owner"] == "李小華"


def test_excel_person_table8_and_unknown(session):
    f = Finding(batch_id=1, sheet_key="t8", raw={"負責單位": "甲部－王大明 (EDR)"})
    assert batchedit.excel_person(session, f) == {"department": "甲部", "owner": "王大明"}
    f = Finding(batch_id=1, sheet_key="t", raw={"部門": "甲部", "負責人": "(未指定)"})
    assert batchedit.excel_person(session, f) == {"department": "甲部", "owner": None}
    assert batchedit.excel_person(session, Finding(batch_id=1, sheet_key="t", raw={"Host": "h"})) == {}
    assert batchedit.excel_person(session, Finding(batch_id=1, sheet_key="t", raw=None)) is None


# M2：預檢後資料變動，一筆都不能套
@pytest.mark.usefixtures("legacy_cross_dept")
def test_preview_then_moved_out_of_scope(client, engine, monkeypatch):
    _import(client, [_row("h1"), _row("h2")])
    ids = _ids(client)
    with _db(engine) as s:
        security.create_user(s, "w", "pw12345", role="dept_admin", display_name="窗口甲", department="甲部")
    _users(engine)
    monkeypatch.setattr(config, "NO_AUTH", False)
    body = {"set_progress": True, "progress": "處理中"}
    _login(client, "w")
    expect = _preview(client, ids, **body)["expect"]
    _login(client, "boss")
    assert client.post("/api/findings/%d/overlay" % ids[1],
                       json={"set_department": True, "department": "乙部"}).status_code == 200
    _login(client, "w")
    r = client.post("/api/findings/bulk-overlay", json=dict(body, ids=ids, expect=expect))
    assert r.status_code == 409 and "#%d" % ids[1] in r.json()["detail"]
    assert all(not f["progress"] for f in _find(client))


def test_preview_then_reimport_removes(client):
    _import(client, [_row("h1"), _row("h2")])
    ids, body = _ids(client), {"set_progress": True, "progress": "處理中"}
    expect = _preview(client, ids, **body)["expect"]
    _import(client, [_row("h1")])
    r = client.post("/api/findings/bulk-overlay", json=dict(body, ids=ids, expect=expect))
    assert r.status_code == 409 and "#%d" % ids[1] in r.json()["detail"]
    assert all(not f["progress"] for f in _find(client))


def test_changed_during_apply_is_not_written(client, engine, monkeypatch):
    _import(client, [_row("h1"), _row("h2"), _row("h3")])
    ids, body = _ids(client), {"set_progress": True, "progress": "處理中"}
    expect = _preview(client, ids, **body)["expect"]
    real, done = security.log_audit, []

    def audit_then_other_user_edits(db, **kw):
        real(db, **kw)
        if not done:                      # 第一筆剛寫完，別人改了第二筆
            done.append(1)
            with _db(engine) as s:
                s.query(Case).filter(Case.host == "h2").one().track_note = "別人改的"
                s.commit()
    monkeypatch.setattr(security, "log_audit", audit_then_other_user_edits)
    j = _bulk(client, ids, expect=expect, **body)
    assert j["changed"] == 2 and [x["host"] for x in j["failed"]] == ["h2"]
    f = {x["host"]: x for x in _find(client)}
    assert not f["h2"]["progress"] and f["h2"]["track_note"] == "別人改的" and f["h3"]["progress"] == "處理中"


# M3：IP 簡寫不可變成關鍵字
@pytest.mark.parametrize("text, n_ips, bad", [
    ("10.1.2.111、112", 1, "112"), ("10.1.2.111-116、118", 6, "118"), ("10.1.2.111,.112", 1, ".112"),
    ("10.1.2.111 111-116", 1, "111-116"), ("10.1.2.111至116", 0, "10.1.2.111至116"),
    ("10.1.2.0/24", 0, "10.1.2.0/24"),
])
def test_ip_shorthand_is_error(text, n_ips, bad):
    p = _parse(text)
    assert len(p["ips"]) == n_ips and p["words"] == []
    assert len(p["errors"]) == 1 and p["errors"][0].startswith(bad)
    row = {"host": "10.9.9.9", "plugin_id": "x"}
    assert _node("S.match(d[0],S.parse(d[1]),[],'10.9.9.9 王大明 112233 118 111-116')", [row, text])["ok"] is False


def test_number_without_ip_is_still_a_word():
    assert _parse("112233 王大明")["words"] == ["112233", "王大明"]
    assert _parse("10.1.2.5:443")["errors"] == []


# M4：整批復原後，申請統計要當那次變更沒發生過
def test_undo_does_not_double_count_applications(client, engine):
    _import(client, [_row("h1")])
    ids = _ids(client)
    assert client.post("/api/findings/%d/overlay" % ids[0],
                       json={"set_progress": True, "progress": "展延送審中"}).status_code == 200

    def hist():
        with _db(engine) as s:
            keys = {c.vuln_key for c in s.query(Case).all()}
            return [a for v in query.apply_history(s, keys).values() for a in v]
    first = hist()
    assert len(first) == 1 and first[0]["result"] is None
    _undo(client, _bulk(client, ids, set_progress=True, progress="處理中")["batch_no"])
    assert hist() == first                                       # 起算日不變
    cleared = _bulk(client, ids, set_progress=True, progress="")["batch_no"]
    wrong = _bulk(client, ids, set_progress=True, progress="例外送審中")["batch_no"]
    _undo(client, wrong)
    _undo(client, cleared)
    assert hist() == first
    act = client.get("/api/my-activity").json()["items"]
    assert not any("batch_no" in (a["detail"] or "") for a in act)


def test_merge_note_keeps_user_dates():
    d = dt.date(2026, 12, 29)
    got = batchedit.merge_note("2026-12-20 已送資安", "2026-12-28 已送資安", d)
    assert got == "2026-12-20 已送資安\n2026-12-29 2026-12-28 已送資安"
    assert batchedit.merge_note(got, "2026-12-28 已送資安", d) == got
    assert batchedit.merge_note("2026-12-20 已送資安", "2026-12-20 已送資安", d) == "2026-12-20 已送資安"


# H1：預檢不寫資料庫；批次不為每一筆重讀整批
def _statements(engine, fn):
    from sqlalchemy import event
    seen = []

    def spy(conn, cur, sql, params, ctx, many):
        seen.append(" ".join(sql.split()))
    event.listen(engine, "before_cursor_execute", spy)
    try:
        fn()
    finally:
        event.remove(engine, "before_cursor_execute", spy)
    return seen


def test_preview_is_read_only_and_batch_loads_findings_once(client, engine):
    _import(client, [_row("h%02d" % i) for i in range(30)])
    ids = _ids(client)
    body = {"set_owner": True, "owner": "李小華", "set_department": True, "department": "丙部"}
    sql = _statements(engine, lambda: _preview(client, ids, **body))
    assert not [q for q in sql if q.split()[0].upper() in ("INSERT", "UPDATE", "DELETE")]

    def whole_batch(q):
        return q.startswith("SELECT") and "FROM finding WHERE finding.batch_id = ?" in q and "finding.id = ?" not in q
    assert len([q for q in sql if whole_batch(q)]) <= 1
    sql = _statements(engine, lambda: _bulk(client, ids, **body))
    assert len([q for q in sql if whole_batch(q)]) == 1


@pytest.mark.parametrize("body", [
    {"set_owner": True, "owner": "李小華"}, {"set_owner": True, "owner": ""},
    {"set_department": True, "department": "丙部"}, {"set_department": True, "department": ""},
    {"set_note": True, "note": "新"}, {"set_note": True, "note": "", "note_mode": "replace"},
    {"set_target": True, "target_date": "2027-01-05"}, {"set_target": True, "target_date": ""},
    {"set_progress": True, "progress": "要申請展延"}, {"set_progress": True, "progress": ""},
    {"set_progress": True, "progress": "資安已確認結案", "confirm_by": "A", "confirm_date": "2026-01-02",
     "confirm_basis": "mail"},
    {"set_progress": True, "progress": "亂寫"},
])
def test_preview_matches_what_apply_does(client, body):
    """預檢是另一段純計算，結果必須跟真的套用一樣。"""
    _import(client, [_row("h1"), _row("h2")])
    ids = _ids(client)
    _bulk(client, ids[:1], set_owner=True, owner="原指定", set_department=True, department="原部", set_note=True,
          note="舊", set_target=True, target_date="2026-11-11", set_progress=True, progress="處理中")
    pv = _preview(client, ids, **body)
    j = _bulk(client, ids, expect=pv["expect"], **body)
    assert j["changed"] == pv["will_change"] and len(j["failed"]) == len(pv["failed"])
    if j["batch_no"]:
        did = [sorted((c["label"], c["old"], c["new"]) for c in it["changes"])
               for it in client.get("/api/batch-edits/%d" % j["batch_no"]).json()["items"]]
        said = [sorted((c["label"], c["old"], c["new"]) for c in it["changes"]) for it in pv["items"] if it["changes"]]
        assert did == said


# ── 獨立檢查第 2 輪（W24-修2）──
# N1：套用／復原每隔一段讓出，別人的單筆存檔才插得進來
def test_batch_yields_to_other_writers(client, monkeypatch):
    naps = []
    monkeypatch.setattr(batchedit, "YIELD_EVERY", 2)
    monkeypatch.setattr(batchedit.time, "sleep", naps.append)
    _import(client, [_row("h%d" % i) for i in range(5)])
    no = _bulk(client, _ids(client), set_progress=True, progress="處理中")["batch_no"]
    assert naps == [batchedit.YIELD_SECONDS] * 2
    _undo(client, no)
    assert naps == [batchedit.YIELD_SECONDS] * 4


# 低2：兩個人同時按復原，後到的不可把紀錄改寫成沒復原
def test_second_concurrent_undo_keeps_record(client, engine, monkeypatch):
    _import(client, [_row("h1"), _row("h2")])
    no = _bulk(client, _ids(client), set_progress=True, progress="處理中")["batch_no"]
    other = _db(engine)
    stale = batchedit.items_of(other, no)      # 第二個人在第一個做完前就讀到清單
    other.commit()
    assert _undo(client, no)["reverted"] == 2
    first = client.get("/api/batch-edits/%d" % no).json()
    rows = {}
    for f in other.query(Finding).all():
        rows.setdefault(cases.key_str(f), []).append(f)
    monkeypatch.setattr(batchedit, "items_of", lambda db, i: stale)
    got = batchedit.undo(other, other.get(BatchEdit, no), "late", rows, lambda f: True, None)
    other.close()
    monkeypatch.undo()
    assert got["reverted"] == 0 and got["kept"] == []
    now = client.get("/api/batch-edits/%d" % no).json()
    assert now["status"] == "已復原" and [i["status"] for i in now["items"]] == ["已復原"] * 2
    assert now["reverted_by"] == first["reverted_by"]


# 低3：套用到一半資料庫忙碌，要講清楚寫了幾筆、批次號，並留總稽核
@pytest.mark.parametrize("fail_at, done", [(3, 2), (1, 0)])
def test_apply_stops_midway_reports_partial(client, engine, monkeypatch, fail_at, done):
    _import(client, [_row("h1"), _row("h2"), _row("h3")])
    ids, real, n = _ids(client), cases.set_overlay, []

    def boom(*a, **kw):
        n.append(1)
        if len(n) == fail_at:
            raise OperationalError("x", {}, Exception("database is locked"))
        return real(*a, **kw)
    monkeypatch.setattr(cases, "set_overlay", boom)
    r = client.post("/api/findings/bulk-overlay", json={"ids": ids, "set_progress": True, "progress": "處理中"})
    monkeypatch.setattr(cases, "set_overlay", real)
    assert r.status_code == 200, r.text
    j = r.json()
    assert j["partial"] is True and j["changed"] == done and len(j["failed"]) == 3 - done
    assert [f["progress"] for f in _find(client)].count("處理中") == done
    with _db(engine) as s:
        log = s.query(AuditLog).filter(AuditLog.action == "bulk_overlay").one().detail
    assert "partial" in log
    if done:
        assert "部分套用" in j["message"] and "整批復原" in j["message"]
        assert _undo(client, j["batch_no"])["reverted"] == done
        assert all(not f["progress"] for f in _find(client))
    else:
        assert j["batch_no"] is None and client.get("/api/batch-edits").json()["items"] == []


# 低4：Excel 只認得部門欄、認不得負責人欄時，復原不可把負責人清空
@pytest.mark.parametrize("head, kept, field, other_field", [
    ({"部門": "甲部", "承辦人": "王大明"}, "王大明", "owner", "department"),
    ({"承辦單位": "甲部", "負責人": "王大明"}, "甲部", "department", "owner"),
    ({"承辦單位": "甲部", "承辦人": "王大明"}, "王大明", "owner", "department"),
])
@pytest.mark.usefixtures("legacy_cross_dept")
def test_unknown_column_is_not_blanked_by_undo(client, head, kept, field, other_field):
    _import(client, [_row("h1", raw=head)])
    no = _bulk(client, _ids(client), set_owner=True, owner="李小華", set_department=True, department="丙部")["batch_no"]
    assert _undo(client, no)["reverted"] == 1
    f = _find(client)[0]
    assert f[field] == kept and f[other_field]


# ── 第 3 輪檢核（W24-修3）──
from sqlalchemy import text as _sql


def _two_rows(client):
    """同一弱點身分兩列（整列原始資料一樣＝同 row_key），一列甲部、一列乙部。"""
    _import(client, [_row("h1", owner="王大明", dept="甲部", raw={"Host": "h1"}),
                     _row("h1", owner="陳甲", dept="乙部", raw={"Host": "h1"})])
    return _ids(client)


def _dept_admin(client, engine, monkeypatch):
    with _db(engine) as s:
        security.create_user(s, "w", "pw12345", role="dept_admin", display_name="窗口甲", department="甲部")
    _users(engine)
    monkeypatch.setattr(config, "NO_AUTH", False)
    _login(client, "w")


def _attach(client, ids, name="a.pdf", body=b"x"):
    return client.post("/api/attachments/bulk?name=%s&ids=%s" % (name, ",".join(map(str, ids))), content=body)


def _count(engine, model):
    with _db(engine) as s:
        return s.query(model).count()


@pytest.fixture
def uploads(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "UPLOAD_DIR", tmp_path / "up")
    return tmp_path / "up"


# 1：取寫入鎖、讓出休息時，這個請求手上不可有開著的交易
def _watch_locks(monkeypatch):
    seen = []
    real_lock = batchedit.lock_for_write

    def lock(db):
        seen.append(("lock", db.in_transaction()))
        real_lock(db)

    def rest(done):
        if done:
            seen.append(("rest", last[0].in_transaction()))
    last = []
    real_latest = batchedit.latest_batch_id

    def latest(db):
        last[:] = [db]
        return real_latest(db)
    monkeypatch.setattr(batchedit, "lock_for_write", lock)
    monkeypatch.setattr(batchedit, "yield_to_others", rest)
    monkeypatch.setattr(batchedit, "latest_batch_id", latest)
    return seen


def test_no_open_transaction_at_lock_or_rest(client, monkeypatch, uploads):
    _import(client, [_row("h1"), _row("h2"), _row("h3")])
    ids = _ids(client)
    expect = _preview(client, ids, set_progress=True, progress="處理中")["expect"]
    seen = _watch_locks(monkeypatch)
    no = _bulk(client, ids, set_progress=True, progress="處理中", expect=expect)["batch_no"]
    _undo(client, no)
    a = _attach(client, ids).json()
    _undo(client, a["batch_no"])
    assert [k for k, _ in seen].count("lock") == 14 and [k for k, _ in seen].count("rest") == 8
    assert not any(open_ for _, open_ in seen)          # lock＝套用 3、上傳 3、復原 2×(3 筆＋收尾)


def test_undo_stops_midway_reports_partial(client, engine, monkeypatch):
    _import(client, [_row("h1"), _row("h2"), _row("h3")])
    no = _bulk(client, _ids(client), set_progress=True, progress="處理中")["batch_no"]
    real, n = batchedit._restore_overlay, []

    def boom(*a, **kw):
        n.append(1)
        if len(n) == 3:
            raise OperationalError("x", {}, Exception("database is locked"))
        return real(*a, **kw)
    monkeypatch.setattr(batchedit, "_restore_overlay", boom)
    r = client.post("/api/batch-edits/%d/undo" % no)
    monkeypatch.setattr(batchedit, "_restore_overlay", real)
    assert r.status_code == 200, r.text
    j = r.json()
    assert j["partial"] is True and j["reverted"] == 2 and "部分復原" in j["message"]
    d = client.get("/api/batch-edits/%d" % no).json()
    assert d["status"] == "部分復原" and d["reverted_at"] and d["reverted_by"]
    with _db(engine) as s:
        assert "partial=1" in s.query(AuditLog).filter(AuditLog.action == "bulk_undo").one().detail
    assert _undo(client, no)["reverted"] == 1          # 再按一次做完剩下的
    assert all(not f["progress"] for f in _find(client))


# 2：舊批的 finding id 不能拿來掛附件；看的是最新一批；沒權限不回主機
def test_bulk_attach_old_id_judged_on_latest(client, engine, monkeypatch, uploads):
    _import(client, [_row("h1"), _row("h2")])
    old = _ids(client)
    _import(client, [_row("h1", owner="陳甲", dept="乙部")])
    _users(engine)
    monkeypatch.setattr(config, "NO_AUTH", False)
    _login(client, "u_wang")
    j = _attach(client, old + [999999]).json()
    assert j["applied"] == 0 and j["batch_no"] is None and _count(engine, Attachment) == 0
    assert j["skipped"] == [{"id": old[0], "error": "無權限"}]
    assert {x["id"] for x in j["failed"]} == {old[1], 999999}


# 3：附件與復原紀錄同一個交易、同一弱點只掛一次、遇忙碌回報部分套用
def test_bulk_attach_no_orphan_when_record_fails(client, engine, monkeypatch, uploads):
    _import(client, [_row("h1"), _row("h2"), _row("h3")])
    ids, real, n = _ids(client), batchedit.add_item, []

    def boom(*a, **kw):
        n.append(1)
        if len(n) == 2:
            raise OperationalError("x", {}, Exception("database is locked"))
        return real(*a, **kw)
    monkeypatch.setattr(batchedit, "add_item", boom)
    r = _attach(client, ids)
    assert r.status_code == 200, r.text
    j = r.json()
    assert j["partial"] is True and j["applied"] == 1 and len(j["failed"]) == 2 and "部分套用" in j["message"]
    assert _count(engine, Attachment) == 1 == _count(engine, BatchEditItem)
    with _db(engine) as s:
        assert "partial=2" in s.query(AuditLog).filter(AuditLog.action == "attach_bulk").one().detail
    assert _undo(client, j["batch_no"])["reverted"] == 1 and _count(engine, Attachment) == 0


def test_bulk_attach_value_error_rolls_back(client, engine, monkeypatch, uploads):
    _import(client, [_row("h1"), _row("h2")])
    ids, real, n = _ids(client), batchedit.add_item, []

    def boom(db, *a, **kw):
        n.append(1)
        if len(n) == 1:
            raise ValueError("壞掉")
        return real(db, *a, **kw)
    monkeypatch.setattr(batchedit, "add_item", boom)
    j = _attach(client, ids).json()
    assert j["applied"] == 1 and len(j["failed"]) == 1
    assert _count(engine, Attachment) == 1 == _count(engine, BatchEditItem) == _count(engine, BatchEdit)


def test_bulk_attach_dedupes_same_vuln_and_off_event_loop(client, engine, monkeypatch, uploads):
    import asyncio
    ids = _two_rows(client)
    real, where = batchedit.add_item, []

    def spy(*a, **kw):
        try:
            asyncio.get_running_loop()
            where.append("loop")
        except RuntimeError:
            where.append("thread")
        return real(*a, **kw)
    monkeypatch.setattr(batchedit, "add_item", spy)
    j = _attach(client, ids).json()
    assert j["applied"] == 1 and _count(engine, Attachment) == 1 and where == ["thread"]


# 4：同一弱點多列，每一列都在範圍內才可以改／復原／掛附件
def test_multi_row_scope_preview_apply_attach(client, engine, monkeypatch, uploads):
    ids = _two_rows(client)
    assert len(ids) == 2
    _dept_admin(client, engine, monkeypatch)
    for i in ids:
        pv = _preview(client, [i], set_progress=True, progress="處理中")
        assert pv["will_change"] == 0 and len(pv["skipped"]) == 1 and pv["items"] == []
        j = _bulk(client, [i], set_progress=True, progress="處理中")
        assert j["changed"] == 0 and len(j["skipped"]) == 1
        a = _attach(client, [i]).json()
        assert a["applied"] == 0 and len(a["skipped"]) == 1
    assert _count(engine, BatchEdit) == 0


def test_multi_row_scope_rechecked_inside_loops(client, engine, monkeypatch, uploads):
    """批次建立時兩列都是甲部；之後第二列轉給乙部：窗口甲不能復原；套用途中轉走也不寫。"""
    _import(client, [_row("h1", raw={"Host": "h1"}), _row("h1", raw={"Host": "h1"})])
    ids = _ids(client)
    _dept_admin(client, engine, monkeypatch)
    no = _bulk(client, ids, set_progress=True, progress="處理中")["batch_no"]
    a = _attach(client, ids).json()["batch_no"]
    with _db(engine) as s:
        s.get(Finding, ids[1]).department = "乙部"
        s.commit()
    for batch in (no, a):
        u = _undo(client, batch)
        assert u["reverted"] == 0 and [k["reason"] for k in u["kept"]] == ["沒有權限"]
    assert _count(engine, Attachment) == 1


# 5：沒有帳號名的批次紀錄不算任何人的；開了驗證，未登入一律 401
def test_batch_edits_need_login_and_name(client, engine, monkeypatch):
    with _db(engine) as s:
        s.add(BatchEdit(username=None, kind="overlay", summary="x", at=dt.datetime.now()))
        s.commit()
        assert batchedit.list_batches(s, None, False) == []
        from types import SimpleNamespace
        from fastapi import HTTPException
        from webvuln import main as m
        monkeypatch.setattr(config, "NO_AUTH", False)
        with pytest.raises(HTTPException) as e:
            m._own_batch(s, SimpleNamespace(username=None, role="user"), 1)
        assert e.value.status_code == 403
    client.cookies.clear()
    assert client.get("/api/batch-edits").status_code == 401
    assert client.get("/api/batch-edits/1").status_code == 401
    assert client.post("/api/batch-edits/1/undo").status_code == 401


# 6：409 訊息不可讓人用任意編號問出主機名稱
def test_stale_message_hides_hosts_without_permission(client, engine, monkeypatch):
    _import(client, [_row("h1"), _row("secret-host", owner="陳甲", dept="乙部")])
    ids = {f["host"]: f["id"] for f in _find(client)}
    _dept_admin(client, engine, monkeypatch)
    body = {"set_progress": True, "progress": "處理中"}
    expect = dict(_preview(client, [ids["h1"]], **body)["expect"], **{str(ids["secret-host"]): "x"})
    r = client.post("/api/findings/bulk-overlay", json=dict(body, ids=[ids["h1"]], expect=expect))
    assert r.status_code == 409 and "secret-host" not in r.json()["detail"]
    assert "#%d" % ids["secret-host"] in r.json()["detail"]


def test_mid_apply_lost_permission_hides_host(client, engine, monkeypatch):
    _import(client, [_row("h1"), _row("h2")])
    ids = _ids(client)
    _dept_admin(client, engine, monkeypatch)
    real, done = security.log_audit, []

    def then_transfer(db, **kw):
        real(db, **kw)
        if not done:
            done.append(1)
            with _db(engine) as s:
                s.get(Finding, ids[1]).department = "乙部"
                s.commit()
    monkeypatch.setattr(security, "log_audit", then_transfer)
    j = _bulk(client, ids, set_progress=True, progress="處理中")
    assert j["changed"] == 1 and len(j["failed"]) == 1 and "host" not in j["failed"][0]


# 7：有原始資料但認不得欄位時，不可把覆蓋值寫成 Excel 原值
def _odd(owner):
    return _row("h1", owner=owner or None, raw={"部門": "甲部", "承辦人": owner})


def test_unknown_column_blank_excel_not_polluted_by_override(client, engine):
    _import(client, [_odd("")])
    ids = _ids(client)
    one = _bulk(client, ids, set_owner=True, owner="王大明")["batch_no"]
    two = _bulk(client, ids, set_owner=True, owner="李小華")["batch_no"]
    _undo(client, two)
    assert _case(engine, "h1")["owner_excel"] is None and _find(client)[0]["owner"] == "王大明"
    _undo(client, one)
    assert not _find(client)[0]["owner"]


def test_unknown_column_cleared_by_reimport_stays_blank(client, engine):
    _import(client, [_odd("王大明")])
    no = _bulk(client, _ids(client), set_owner=True, owner="李小華")["batch_no"]
    _import(client, [_odd("")])
    assert _undo(client, no)["reverted"] == 1
    assert not _find(client)[0]["owner"] and _case(engine, "h1")["owner_excel"] is None


# ── 第 4 輪檢核（W24-修4）──
def test_undo_wrap_up_takes_write_lock_before_reading(client, engine):
    """收尾也要照「先拿寫入鎖、再讀、再寫」，不可先讀批次表頭才升級成寫入。"""
    _import(client, [_row("h1"), _row("h2")])
    no = _bulk(client, _ids(client), set_progress=True, progress="處理中")["batch_no"]
    sql = _statements(engine, lambda: _undo(client, no))
    last_item = max(i for i, q in enumerate(sql) if q.startswith("UPDATE batch_edit_item"))
    wrap = sql[last_item + 1:]
    head_read = next(i for i, q in enumerate(wrap) if q.startswith("SELECT") and "FROM batch_edit " in q + " ")
    assert any(q.startswith("UPDATE case_overlay SET id=id") for q in wrap[:head_read]), wrap


def _undo_logs(engine):
    with _db(engine) as s:
        return [a.detail for a in s.query(AuditLog).filter(AuditLog.action == "bulk_undo")]


def test_undo_that_restores_nothing_keeps_record(client, engine):
    _import(client, [_row("h1")])
    ids = _ids(client)
    # 整批沒有一筆復原得回去（之後又被改過）：不可蓋上復原時間與復原人，但要留稽核
    no = _bulk(client, ids, set_progress=True, progress="處理中")["batch_no"]
    _bulk(client, ids, set_progress=True, progress="要申請展延")
    assert len(_undo(client, no)["kept"]) == 1
    d = client.get("/api/batch-edits/%d" % no).json()
    assert d["status"] == "未復原" and d["reverted_at"] is None and d["reverted_by"] is None
    assert len(_undo_logs(engine)) == 1
    # 已經全部復原過再按一次：表頭與稽核都不動
    no = _bulk(client, ids, set_progress=True, progress="處理中")["batch_no"]
    _undo(client, no)
    with _db(engine) as s:
        b = s.get(BatchEdit, no)
        b.reverted_at, b.reverted_by = dt.datetime(2026, 1, 1, 8, 0), "first"
        s.commit()
    logs = _undo_logs(engine)
    assert _undo(client, no) == {"no": no, "reverted": 0, "kept": []}
    d = client.get("/api/batch-edits/%d" % no).json()
    assert d["reverted_by"] == "first" and d["reverted_at"] == "2026-01-01T08:00:00"
    assert _undo_logs(engine) == logs
