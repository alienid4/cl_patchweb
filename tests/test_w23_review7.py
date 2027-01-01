"""W23-F7：非最高管理員拿不到完整員編（批次預檢／明細、操作紀錄，以及所有讀取端點掃一遍）。"""
import re

import pytest
from sqlalchemy import select

from webvuln import config, roles
from webvuln.main import app
from webvuln.models import DirectoryEntry
from test_w23_review3 import A, B, account, factory, finding, imp, login, person, row

EMPS = ("EMPAA0001", "EMPBB0002", "EMPCC0003", "EMPWW0004", "EMPRR0005", "EMPXX9")


def _world(client, engine, monkeypatch):
    with factory(engine)() as s:
        es = {e: person(s, e, n, d, email=m) for e, n, d, m in (
            (EMPS[0], "王小明", A, "a@x.tw"), (EMPS[1], "王小明", A, "b@x.tw"), (EMPS[2], "李四", A, "c@x.tw"),
            (EMPS[3], "甲窗口", A, "w@x.tw"), (EMPS[4], "唯讀員", B, "r@x.tw"))}
        s.commit()
        ids = {k: "d:%d" % v.id for k, v in es.items()}
        account(s, "boss", "super_admin")
        account(s, "win", "dept_admin", name="甲窗口", emp=EMPS[3])
        account(s, "plain", name="李四", emp=EMPS[2])
        for name, role, dept in (("audit", "company_ro", None), ("chief", "manager", [A])):
            u = account(s, name, emp=EMPS[4] if name == "audit" else None)
            roles.grant(s, "boss", u, role, dept, "A-1", "測試")
        s.commit()
    imp(client, [row(1, "王小明"), row(2, "王小明")])
    monkeypatch.setattr(config, "NO_AUTH", False)
    login(client, "boss")
    r = client.post("/api/roles/unresolved/assign",
                    json={"finding_id": finding(engine, "p1").id, "employee_id": EMPS[0]})
    assert r.status_code == 200, r.text
    return ids


def _leaks(text):
    return sorted(e for e in EMPS if e in text)


def _bulk(engine, pick, owner="王小明"):
    return {"ids": [finding(engine, "p1").id], "set_owner": True, "owner": owner, "owner_pick": pick}


@pytest.mark.parametrize("target", [(1, "王小明"), (2, "李四")])
def test_window_preview_and_batch_detail_are_masked(client, engine, monkeypatch, target):
    ids = _world(client, engine, monkeypatch)
    body = _bulk(engine, ids[EMPS[target[0]]], target[1])
    login(client, "win")
    pre = client.post("/api/findings/bulk-overlay/preview", json=body)
    assert pre.status_code == 200 and pre.json()["will_change"] == 1, pre.text
    assert _leaks(pre.text) == []
    assert any(c["label"] == "負責人員編" for c in pre.json()["items"][0]["changes"])   # 換人仍看得出來
    r = client.post("/api/findings/bulk-overlay", json=dict(body, expect=pre.json()["expect"]))
    assert r.status_code == 200 and r.json()["changed"] == 1, r.text
    d = client.get("/api/batch-edits/%d" % r.json()["batch_no"])
    assert d.status_code == 200 and _leaks(d.text) == [], d.text


def test_super_still_sees_full_numbers(client, engine, monkeypatch):
    ids = _world(client, engine, monkeypatch)
    p = client.post("/api/findings/bulk-overlay/preview", json=_bulk(engine, ids[EMPS[1]])).json()
    assert [(c["old"], c["new"]) for c in p["items"][0]["changes"]] == [(EMPS[0], EMPS[1])]


def test_short_or_identical_masks_say_so_without_numbers():
    from webvuln import batchedit
    st = dict(owner="王", department=A, track_note=None, target_date=None, status="", owner_emp="12")
    for old, new, want in (("12", "34", ("（已指定）", "（同名另一位）")),
                           ("AA0001", "BB0001", ("（已指定）", "（同名另一位）")),
                           (None, "34", ("（空白）", "（已指定）")),
                           ("AA0001", None, ("**0001", "（空白）"))):
        got = batchedit.changes_between(dict(st, owner_emp=old), dict(st, owner_emp=new))
        assert [(c["old"], c["new"]) for c in got] == [want], (old, new)


@pytest.mark.parametrize("who", ["audit", "chief", "win", "plain"])
def test_no_read_endpoint_hands_out_full_numbers(client, engine, monkeypatch, who):
    ids = _world(client, engine, monkeypatch)
    # 先做出批次紀錄與轉單紀錄，明細端點才有東西可看
    login(client, "win")
    r = client.post("/api/findings/bulk-overlay", json=_bulk(engine, ids[EMPS[1]]))
    assert r.status_code == 200 and r.json()["changed"] == 1, r.text
    body = {"ids": [finding(engine, "p1").id], "owner": "李四", "owner_pick": ids[EMPS[2]], "department": A,
            "reason": "換人"}
    pre = client.post("/api/transfers/preview", json=body)
    assert pre.status_code == 200 and _leaks(pre.text) == [], pre.text
    r = client.post("/api/transfers", json=dict(body, expect=pre.json()["expect"]))
    assert r.status_code == 200 and r.json()["changed"] == 1 and _leaks(r.text) == [], r.text
    login(client, who)
    own = {"audit": EMPS[4], "win": EMPS[3], "plain": EMPS[2]}.get(who)   # 自己的員編不算外露
    f = finding(engine, "p1").id
    fill = {"finding_id": f, "batch_no": 1, "transfer_no": 1, "att_id": 1, "batch_id": 1, "user_id": 1}
    seen = 0
    for route in app.routes:
        path = getattr(route, "path", "")
        if not path.startswith("/api/") or "GET" not in getattr(route, "methods", ()):
            continue
        url = re.sub(r"\{(\w+)\}", lambda m: str(fill.get(m[1], 1)), path)
        for q in ("", "?q=王小"):
            r = client.get(url + q)
            if r.status_code != 200 or "json" not in r.headers.get("content-type", ""):
                continue
            seen += 1
            text = r.text
            if path == "/api/me":
                continue
            assert [e for e in _leaks(text) if e != own] == [], (who, url + q, text[:600])
    assert seen > 10
