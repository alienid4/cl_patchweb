"""W23-F5：比較清單完整匯出放行「已轉出」的舊列，現行承辦欄清空；舊批三個端點同一套判斷。"""
import io

import pytest
from openpyxl import load_workbook
from sqlalchemy import select

from webvuln import config
from webvuln.models import Case
from test_w23_review3 import A, B, account, factory, finding, imp, login, person, row

SECRETS = ("乙部機密備註", "2026-09-30", "處理中")


def _row(i, owner, dept=A):
    return row(i, owner, dept, raw={"host": "h%d" % i})


def _people(engine):
    with factory(engine)() as s:
        person(s, "E1", "王一")
        person(s, "E2", "李二", B)
        s.commit()
        account(s, "u1", name="王一", emp="E1")
        account(s, "win", "dept_admin", name="甲窗口")
        account(s, "boss", "super_admin")


def _moved_by_excel(client, engine):
    """第一批在甲部王一名下，第二批 Excel 改派給乙部李二，乙部之後寫了承辦欄。回第一批那一列的 id。"""
    _people(engine)
    imp(client, [_row(1, "王一")], "a.xlsx")
    old = finding(engine).id
    imp(client, [_row(1, "李二", B)], "b.xlsx")
    r = client.post("/api/findings/%d/overlay" % finding(engine).id,
                    json={"set_note": True, "note": "乙部機密備註", "set_target": True, "target_date": "2026-09-30",
                          "set_progress": True, "progress": "處理中"})
    assert r.status_code == 200, r.text
    return old


def _sheet_text(content: bytes) -> str:
    wb = load_workbook(io.BytesIO(content))
    return "\n".join(str(c) for ws in wb.worksheets for r in ws.iter_rows(values_only=True) for c in r if c is not None)


def _export(client, ids):
    return client.post("/api/export/rows", json={"ids": ids})


@pytest.mark.parametrize("who", ["u1", "win"])
def test_moved_out_rows_export_with_current_fields_blank(client, engine, monkeypatch, who):
    old = _moved_by_excel(client, engine)
    monkeypatch.setattr(config, "NO_AUTH", False)
    login(client, who)
    if who == "u1":   # W80：一般使用者沒有比較畫面，舊批的列一律不給
        assert client.get("/api/compare/rows?side=minus&metric=unresolved").status_code == 403
        assert _export(client, [old]).status_code == 403
        return
    minus = client.get("/api/compare/rows?side=minus&metric=unresolved").json()
    assert [r["id"] for r in minus] == [old]
    r = _export(client, [old])
    assert r.status_code == 200, r.text
    text = _sheet_text(r.content)
    assert "h1" in text                                   # 當批內容照給
    assert not [x for x in SECRETS if x in text]
    assert _export(client, [old, finding(engine).id]).status_code == 403   # 現行那一列本來就不是我的


def test_full_scope_export_keeps_current_fields(client, engine, monkeypatch):
    old = _moved_by_excel(client, engine)
    monkeypatch.setattr(config, "NO_AUTH", False)
    login(client, "boss")
    assert "乙部機密備註" in _sheet_text(_export(client, [old]).content)


def test_gone_row_that_had_moved_exports_blank(client, engine, monkeypatch):
    old = _moved_by_excel(client, engine)
    imp(client, [_row(2, "李二", B)], "c.xlsx")
    monkeypatch.setattr(config, "NO_AUTH", False)
    login(client, "win")
    r = _export(client, [old])
    assert r.status_code == 200, r.text
    assert not [x for x in SECRETS if x in _sheet_text(r.content)]


def test_old_row_that_was_never_mine_is_still_refused(client, engine, monkeypatch):
    _people(engine)
    imp(client, [_row(1, "李二", B)], "a.xlsx")
    old = finding(engine).id
    imp(client, [_row(1, "李二", B)], "b.xlsx")
    monkeypatch.setattr(config, "NO_AUTH", False)
    for who in ("u1", "win"):
        login(client, who)
        assert _export(client, [old]).status_code == 403


def test_old_batch_whole_export_uses_same_judgement(client, engine, monkeypatch):
    """系統指定把舊列轉到乙部後，比較畫面不列它、清單匯出擋它，整批匯出也不能帶出。"""
    _people(engine)
    imp(client, [_row(1, "王一"), _row(2, "王一")], "a.xlsx")
    old_batch = client.get("/api/batches").json()[0]["id"]
    old = finding(engine, "p1").id
    imp(client, [_row(1, "王一"), _row(2, "王一")], "b.xlsx")
    with factory(engine)() as s:
        c = s.execute(select(Case).where(Case.host == "h1")).scalar_one()
        c.department_override = B
        s.commit()
    monkeypatch.setattr(config, "NO_AUTH", False)
    login(client, "win")
    assert [r["host"] for r in client.get("/api/compare/rows?side=prev&metric=unresolved").json()] == ["h2"]
    assert _export(client, [old]).status_code == 403
    r = client.get("/api/export?batch_id=%d" % old_batch)
    assert r.status_code == 200, r.text
    text = _sheet_text(r.content)
    assert "h2" in text and "h1" not in text
