"""W23 併入 main：main 端新入口（原始資料 W21、貼上申請表 W25）要套角色權限與員編單一入口。"""
import pytest

from webvuln import config, roles
from test_w23_review3 import A, B, account, factory, finding, imp, login, person, row

E1, E2, E4, EW, ER = "EMPAA0001", "EMPBB0002", "EMPCC0004", "EMPWW0005", "EMPRR0006"
IP1, IP2, IP3 = "10.1.1.1", "10.1.1.2", "10.1.1.3"


@pytest.fixture
def world(client, engine, monkeypatch):
    with factory(engine)() as s:
        for emp, name, dept in ((E1, "王小明", A), (E2, "王小明", A), (E4, "李四", A), (EW, "甲窗口", A), (ER, "唯讀員", B)):
            person(s, emp, name, dept)
        s.commit()
        account(s, "boss", "super_admin")
        account(s, "win", "dept_admin", name="甲窗口", emp=EW)
        account(s, "plain", name="李四", emp=E4)
        u = account(s, "audit", emp=ER)
        roles.grant(s, "boss", u, "company_ro", None, "A-1", "測試")
        s.commit()
    imp(client, [dict(row(i, o, d), host=ip, raw={"負責人": o, "備考": "原始%d" % i}) for i, o, d, ip in (
        (1, "王小明", A, IP1), (2, "李四", A, IP2), (3, "趙六", B, IP3))])
    monkeypatch.setattr(config, "NO_AUTH", False)
    login(client, "boss")
    assert client.post("/api/roles/unresolved/assign",
                       json={"finding_id": finding(engine, "p1").id, "employee_id": E1}).status_code == 200
    return engine


def _raw(client, engine, pid):
    return client.get("/api/findings/%d/raw" % finding(engine, pid).id)


def test_raw_follows_read_scope(client, world):
    for who, seen in (("plain", ["p2"]), ("win", ["p1", "p2"]), ("audit", ["p1", "p2", "p3"])):
        login(client, who)
        got = [p for p in ("p1", "p2", "p3") if _raw(client, world, p).status_code == 200]
        assert got == seen, who


def _paste(client, text, **choices):
    pre = client.post("/api/table-import/preview", json={"text": text, "choices": choices})
    assert pre.status_code == 200, pre.text
    return pre.json()


def _apply(client, text, pre, **choices):
    r = client.post("/api/table-import/apply", json={"text": text, "choices": choices, "expect": pre["expect"]})
    assert r.status_code == 200, r.text
    return r.json()


@pytest.mark.parametrize("who_to", ["王小明(%s)" % E2, "王小明(%s)" % E1])
def test_paste_plain_user_cannot_reassign(client, world, who_to):
    login(client, "plain")
    text = "IP\t弱點編號\t負責人\n%s\tp2\t%s" % (IP2, who_to)
    pre = _paste(client, text)
    item = pre["groups"][0]["items"][0]
    assert item["outcome"] == "blocked" and "部門窗口" in item["error"] and pre["can_apply"] is False
    assert finding(world, "p2").owner == "李四" and finding(world, "p2").owner_emp == E4


def test_paste_window_same_name_swap_writes_employee_number(client, world):
    login(client, "win")
    assert finding(world, "p1").owner_emp == E1
    text = "IP\t弱點編號\t負責人\n%s\tp1\t王小明(%s)" % (IP1, E2)
    pre = _paste(client, text)
    assert pre["totals"]["will_change"] == 1, pre
    assert [c["label"] for c in pre["groups"][0]["items"][0]["changes"]] == ["負責人員編"]
    assert E1 not in str(pre["groups"]) and E2 not in str(pre["groups"]).replace("(%s)" % E2, "")
    out = _apply(client, text, pre)
    assert out["changed"] == 1, out
    assert finding(world, "p1").owner_emp == E2
    detail = client.get("/api/batch-edits/%d" % out["batch_no"])
    assert E1 not in detail.text and E2 not in detail.text


def test_paste_rename_preview_matches_what_is_written(client, world):
    """換成名錄上的人：預覽顯示指定員編，套用後寫進同一位（單一寫入點）。"""
    login(client, "boss")
    text = "IP\t弱點編號\t負責人\n%s\tp1\t李四" % IP1
    pre = _paste(client, text)
    emp = [c for c in pre["groups"][0]["items"][0]["changes"] if c["label"] == "負責人員編"]
    assert [(c["old"], c["new"]) for c in emp] == [(E1, E4)]
    assert _apply(client, text, pre)["changed"] == 1
    assert (finding(world, "p1").owner, finding(world, "p1").owner_emp) == ("李四", E4)


def test_paste_transfer_writes_employee_number(client, world):
    login(client, "boss")
    text = "IP\t弱點編號\t負責人\t部門\t原因\n%s\tp3\t王小明(%s)\t%s\t調整" % (IP3, E2, A)
    pre = _paste(client, text, ack_same_name=True)
    out = _apply(client, text, pre, ack_same_name=True)
    assert out["changed"] == 1 and out["transfer_nos"], out
    assert finding(world, "p3").owner_emp == E2


def test_paste_read_only_role_is_refused(client, world):
    login(client, "audit")
    r = client.post("/api/table-import/preview", json={"text": "IP\t處理進度\n%s\t處理中" % IP1, "choices": {}})
    assert r.status_code == 403
