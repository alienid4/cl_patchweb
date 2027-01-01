"""W23-F6：同名不同員編的改派——預檢看得出有換、跨部門要走轉單、停用的人不能挑。"""
import pytest
from sqlalchemy import select

from webvuln import config
from webvuln.models import Case, DirectoryEntry
from test_w23_review3 import A, B, account, factory, finding, imp, login, person, row


def _setup(client, engine, monkeypatch, who="boss", off=False):
    """甲部兩位同名（E1、E2）＋乙部一位（E3）；弱點先指定給 E1。off＝E2 在名錄上停用。"""
    with factory(engine)() as s:
        es = {e: person(s, e, "王小明", d) for e, d in (("E1", A), ("E2", A), ("E3", B))}
        s.commit()
        ids = {k: "d:%d" % v.id for k, v in es.items()}
        account(s, "boss", "super_admin")
        account(s, "win", "dept_admin", name="甲窗口")
    imp(client, [row(1, "王小明")])
    monkeypatch.setattr(config, "NO_AUTH", False)
    login(client, "boss")
    r = client.post("/api/findings/%d/overlay" % finding(engine).id,
                    json={"set_owner": True, "owner": "王小明", "owner_pick": ids["E1"]})
    assert r.status_code == 200 and finding(engine).owner_emp == "E1", r.text
    if off:
        with factory(engine)() as s:
            s.execute(select(DirectoryEntry).where(DirectoryEntry.employee_id == "E2")).scalar_one().enabled = False
            s.commit()
    login(client, who)
    return ids


def _bulk_body(engine, pick):
    return {"ids": [finding(engine).id], "set_owner": True, "owner": "王小明", "owner_pick": pick}


@pytest.mark.parametrize("who", ["boss", "win"])
def test_preview_then_apply_same_name_reassign(client, engine, monkeypatch, who):
    ids = _setup(client, engine, monkeypatch, who)
    body = _bulk_body(engine, ids["E2"])
    pre = client.post("/api/findings/bulk-overlay/preview", json=body)
    assert pre.status_code == 200, pre.text
    p = pre.json()
    assert p["will_change"] == 1 and p["unchanged"] == 0, p
    want = ("E1", "E2") if who == "boss" else ("（已指定）", "（同名另一位）")   # W23-F7：非最高管理員不看員編
    assert [(c["old"], c["new"]) for c in p["items"][0]["changes"]] == [want]
    r = client.post("/api/findings/bulk-overlay", json=dict(body, expect=p["expect"]))
    assert r.status_code == 200 and r.json()["changed"] == 1, r.text
    assert finding(engine).owner_emp == "E2"


def test_preview_picking_the_same_person_is_unchanged(client, engine, monkeypatch):
    ids = _setup(client, engine, monkeypatch)
    p = client.post("/api/findings/bulk-overlay/preview", json=_bulk_body(engine, ids["E1"])).json()
    assert (p["will_change"], p["unchanged"]) == (0, 1), p


def _emp(engine):
    with factory(engine)() as s:
        return (finding(engine).owner_emp, s.execute(select(Case.owner_emp)).scalar_one())


@pytest.mark.parametrize("who", ["boss", "win"])
def test_single_edit_cannot_move_to_same_name_in_other_department(client, engine, monkeypatch, who):
    ids = _setup(client, engine, monkeypatch, who)
    r = client.post("/api/findings/%d/overlay" % finding(engine).id,
                    json={"set_owner": True, "owner": "王小明", "owner_pick": ids["E3"]})
    assert r.status_code == 400 and "轉單" in r.json()["detail"], r.text
    assert _emp(engine) == ("E1", "E1")


@pytest.mark.parametrize("who", ["boss", "win"])
def test_bulk_cannot_move_to_same_name_in_other_department(client, engine, monkeypatch, who):
    ids = _setup(client, engine, monkeypatch, who)
    body = _bulk_body(engine, ids["E3"])
    p = client.post("/api/findings/bulk-overlay/preview", json=body).json()
    assert p["will_change"] == 0 and "轉單" in p["failed"][0]["error"], p
    r = client.post("/api/findings/bulk-overlay", json=body)
    assert r.status_code == 200 and r.json()["changed"] == 0, r.text
    assert _emp(engine) == ("E1", "E1")


def test_disabled_same_name_cannot_be_picked(client, engine, monkeypatch):
    ids = _setup(client, engine, monkeypatch, off=True)
    fid = finding(engine).id
    r = client.post("/api/findings/%d/overlay" % fid,
                    json={"set_owner": True, "owner": "王小明", "owner_pick": ids["E2"]})
    assert r.status_code == 400, r.text
    body = _bulk_body(engine, ids["E2"])
    p = client.post("/api/findings/bulk-overlay/preview", json=body).json()
    assert p["will_change"] == 0 and p["failed"], p
    assert client.post("/api/findings/bulk-overlay", json=body).json()["changed"] == 0
    assert _emp(engine) == ("E1", "E1")


def test_saving_current_owner_still_works_after_they_are_disabled(client, engine, monkeypatch):
    """現任負責人停用了，只改備註（畫面沒帶挑選）要能存。"""
    _setup(client, engine, monkeypatch)
    with factory(engine)() as s:
        s.execute(select(DirectoryEntry).where(DirectoryEntry.employee_id == "E1")).scalar_one().enabled = False
        s.commit()
    r = client.post("/api/findings/%d/overlay" % finding(engine).id,
                    json={"set_owner": True, "owner": "王小明", "set_note": True, "note": "備註"})
    assert r.status_code == 200 and finding(engine).owner_emp == "E1", r.text
