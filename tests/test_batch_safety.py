"""W24 批次修改補安全：IP 區間／弱點編號、備註附加、預檢、批次紀錄與整批復原、22 台案例。"""
from __future__ import annotations

import datetime as dt
import json
import shutil
import subprocess
from pathlib import Path

import pytest
from sqlalchemy.orm import Session, sessionmaker

from webvuln import batchedit, config, security
from webvuln.models import Attachment, AuditLog, BatchEdit, Case, Finding

_JS = Path(__file__).resolve().parents[1] / "frontend" / "js" / "iprange.js"
TODAY = dt.date.today().isoformat()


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
    assert _note(client, "h1") == "%s 原本的\n%s 已送資安" % (TODAY, TODAY)
    assert _note(client, "h2") == "%s 已送資安" % TODAY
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
    """本人把負責人換給別人後，那筆已不在自己範圍：自己復原不了，管理員可以。"""
    _import(client, [_row("h1")])
    _users(engine)
    monkeypatch.setattr(config, "NO_AUTH", False)
    _login(client, "u_wang")
    no = _bulk(client, _findings_all(engine), set_owner=True, owner="李小華")["batch_no"]
    r = _undo(client, no)
    assert r["reverted"] == 0 and r["kept"][0]["reason"] == "沒有權限"
    _login(client, "boss")
    assert _undo(client, no)["reverted"] == 1
    assert _case(engine, "h1")["owner_override"] is None


def _findings_all(engine):
    with _db(engine) as s:
        return [f.id for f in s.query(Finding).all()]


# ── 整批復原 ──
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
        assert s.query(AuditLog).filter(AuditLog.action == "bulk_undo").count() == 2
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


def test_reimport_keeps_overlay_and_undo_uses_new_excel_value(client, engine):
    _import(client, [_row("h1")])
    no = _bulk(client, _ids(client), set_owner=True, owner="李小華", set_department=True, department="丙部",
               set_note=True, note="備註", set_progress=True, progress="處理中")["batch_no"]
    _import(client, [_row("h1", owner="新承辦", dept="新部門")])     # Excel 換人了
    f = _find(client)[0]
    assert (f["owner"], f["department"], f["progress"]) == ("李小華", "丙部", "處理中") and f["track_note"].endswith("備註")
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
