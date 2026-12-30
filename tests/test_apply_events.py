"""W16 申請事件表：清孤兒／刪批／還原／弱點鍵轉換後，申請累計不倒退。"""
import pytest
from sqlalchemy import delete, inspect, select

from webvuln import applyevents, casebackup, cases, rowkey
from webvuln.db import _make_engine, init_db
from webvuln.models import ApplyEvent, AuditLog, Base, Case
from tests.test_submitted import _batch1, _f, _imp, _ids, _mark, d

H, H9 = "10.40.0.1", "10.40.0.9"


def _stats(client, **params):
    return client.get("/api/report", params=params).json()["apply_stats"]


def _events(session):
    session.rollback()
    return [(e.vuln_key, e.progress) for e in session.execute(select(ApplyEvent).order_by(ApplyEvent.id)).scalars()]


def _submit_then_gone(client):
    """送審 → 下一批這筆從來源消失（變成孤兒案件）。"""
    _imp(client, _batch1(), "a.xlsx")
    _mark(client, _ids(client)[H], "展延送審中")
    _imp(client, _batch1()[1:], "b.xlsx")


def test_each_application_is_an_event(client, session):
    _imp(client, _batch1(), "a.xlsx")
    ids = _ids(client)
    _mark(client, ids[H], "展延送審中")
    _mark(client, ids["10.40.0.2"], "例外送審中")
    _mark(client, ids["10.40.0.5"], "等複掃")                 # 結案申請
    _mark(client, ids[H], "展延送審中", set_note=True, note="同值重存")
    assert [p for _, p in _events(session)] == ["展延送審中", "例外送審中", "等複掃"]
    assert _stats(client)["total"] == 2                       # 累計仍只算展延／例外


def test_event_rolls_back_with_its_audit(client, session):
    _imp(client, _batch1(), "a.xlsx")
    session.add(AuditLog(action="set_overlay", target="vuln:k", detail="{'progress': '展延送審中'}"))
    session.flush()
    session.rollback()
    assert _events(session) == []


def test_unrelated_audit_makes_no_event(client, session):
    _imp(client, _batch1(), "a.xlsx")
    session.add(AuditLog(action="set_overlay", target="vuln:k", detail="{'note': 'progress'}"))
    session.add(AuditLog(action="login", target="user:x", detail="progress"))
    session.commit()
    assert _events(session) == []


def test_purge_orphans_does_not_lower_total(client, session):
    _submit_then_gone(client)
    before = _stats(client)
    assert before["total"] == 1
    assert client.post("/api/cases/purge-orphans").json()["deleted"] == 1
    after = _stats(client)
    assert (after["total"], after["gone"]) == (before["total"], before["gone"])


def test_purged_history_keeps_department_scope(client):
    _submit_then_gone(client)
    client.post("/api/cases/purge-orphans")
    assert _stats(client, department="資訊架構部")["total"] == 1
    assert _stats(client, department="應用系統部")["total"] == 0


def test_purge_is_one_transaction(client, session, monkeypatch):
    _submit_then_gone(client)
    c = session.execute(select(Case).where(Case.host == H)).scalars().one()
    c.department = "新部門"
    session.commit()

    def boom():
        raise RuntimeError("寫到一半")
    monkeypatch.setattr(session, "commit", boom)
    with pytest.raises(RuntimeError):
        cases.purge_orphans(session)
    session.rollback()
    assert session.execute(select(Case).where(Case.host == H)).scalars().first() is not None
    assert session.execute(select(ApplyEvent.department)).scalars().all() == ["資訊架構部"]


def test_delete_batch_then_purge_does_not_lower_total(client, session):
    _imp(client, _batch1(), "a.xlsx")
    _imp(client, _batch1() + [_f(9, remediation_due=d(10))], "b.xlsx")
    _mark(client, _ids(client)[H9], "展延送審中")
    bid = client.get("/api/snapshot-meta").json()["batch_id"]
    assert client.delete(f"/api/batches/{bid}").status_code == 200
    assert _stats(client)["total"] == 1
    client.post("/api/cases/purge-orphans")
    assert _stats(client)["total"] == 1
    assert len(_events(session)) == 1


def test_delete_batch_keeps_approval_event(client, session):
    _imp(client, _batch1(), "a.xlsx")
    _mark(client, _ids(client)[H], "例外送審中")
    b2 = _batch1()
    b2[0] = _f(1, remediation_due=d(10), exception_due=d(120), remark="例外管理(iForm_1)")
    _imp(client, b2, "b.xlsx")
    bid = client.get("/api/snapshot-meta").json()["batch_id"]
    assert client.delete(f"/api/batches/{bid}").status_code == 200
    assert (_stats(client)["total"], _stats(client)["approved"]) == (1, 1)
    assert len(_events(session)) == 2


def test_restore_then_change_does_not_lower_total(client, session):
    """備份帶到沒有歷史的那台：還原的送審要留下事件，之後改掉也不能從累計消失。"""
    _imp(client, _batch1(), "a.xlsx")
    ids = _ids(client)
    _mark(client, ids[H], "展延送審中")
    data = casebackup.export(session)
    session.rollback()
    session.execute(delete(AuditLog))
    session.execute(delete(ApplyEvent))
    session.execute(delete(Case))
    session.commit()
    assert client.post("/api/cases/restore", json={"data": data, "apply": True}).status_code == 200
    assert _stats(client)["total"] == 1
    _mark(client, ids[H], "處理中")
    st = _stats(client)
    assert (st["total"], st["cancelled"]) == (1, 1)


def test_restore_preview_writes_no_event(client, session):
    _imp(client, _batch1(), "a.xlsx")
    _mark(client, _ids(client)[H], "展延送審中")
    data = casebackup.export(session)
    session.rollback()
    _mark(client, _ids(client)[H], "")
    n = len(_events(session))
    client.post("/api/cases/restore", json={"data": data, "overwrite": True})
    assert len(_events(session)) == n


def test_batch_undo_is_recorded_and_not_counted(client, session):
    _imp(client, _batch1(), "a.xlsx")
    r = client.post("/api/findings/bulk-overlay",
                    json={"ids": [_ids(client)[H]], "set_progress": True, "progress": "展延送審中"}).json()
    client.post(f"/api/batch-edits/{r['batch_no']}/undo")
    assert len(_events(session)) == 2
    assert _stats(client)["total"] == 0          # 既有規則：整批復原＝沒發生過


def test_rowkey_migration_does_not_lower_total(client, session):
    _imp(client, _batch1(), "a.xlsx")
    ids = _ids(client)
    _mark(client, ids[H], "展延送審中")
    _mark(client, ids[H], "處理中")
    assert _stats(client)["total"] == 1
    rowkey.migrate(session, log=lambda *_: None)
    assert all(k.startswith(rowkey.PREFIX) for k, _ in _events(session))
    assert _stats(client)["total"] == 1


def test_rowkey_fan_out_does_not_inflate(client, session):
    fs = _batch1()
    fs.append(_f(1, remediation_due=d(10), raw={"Plugin ID": "201", "Host": H, "x": 2}))
    _imp(client, fs, "a.xlsx")
    fid = _ids(client)[H]
    _mark(client, fid, "展延送審中")
    _mark(client, fid, "處理中")
    rowkey.migrate(session, log=lambda *_: None)
    assert _stats(client)["total"] == 1


def test_backfill_from_old_audit_once(client, session):
    _imp(client, _batch1(), "a.xlsx")
    ids = _ids(client)
    _mark(client, ids[H], "展延送審中")
    _mark(client, ids[H], "處理中")
    session.rollback()
    session.execute(delete(ApplyEvent))          # 模擬升版前：只有操作紀錄
    session.commit()
    assert applyevents.backfill(session) == 2
    assert applyevents.backfill(session) == 0
    assert _stats(client)["total"] == 1


def test_init_db_creates_table_and_backfills(tmp_path):
    eng = _make_engine("sqlite:///" + (tmp_path / "old.db").as_posix())
    Base.metadata.create_all(eng)
    with eng.begin() as c:
        c.exec_driver_sql("DROP TABLE apply_event")
        c.exec_driver_sql("INSERT INTO audit_log(at,action,target,detail) VALUES('2026-12-01 09:00:00',"
                          "'set_overlay','vuln:v2|k','{''progress'': ''展延送審中''}')")
    init_db(eng)
    init_db(eng)
    assert "apply_event" in inspect(eng).get_table_names()
    with eng.connect() as c:
        assert c.exec_driver_sql("SELECT count(*) FROM apply_event").scalar() == 1
        assert c.exec_driver_sql("SELECT count(*) FROM audit_log").scalar() == 1
    eng.dispose()


def _four(client):
    s = _stats(client)
    return {k: s[k] for k in ("total", "waiting", "approved", "renewal")}


def _approved_batch():
    b = _batch1()
    b[0] = _f(1, remediation_due=d(10), first_extension_due=d(120), remark="首次展延(iForm_1)")
    return b


def test_restore_over_approved_does_not_recount(client):
    """審查 M1：送審中→匯入自動解除（核准）→套用舊備份，是同一次申請，累計不變。"""
    _imp(client, _batch1(), "a.xlsx")
    _mark(client, _ids(client)[H], "展延送審中")
    data = client.get("/api/cases/backup").json()
    _imp(client, _approved_batch(), "b.xlsx")
    before = _four(client)
    assert before == {"total": 1, "waiting": 0, "approved": 1, "renewal": 0}
    r = client.post("/api/cases/restore", json={"data": data, "apply": True, "overwrite": True})
    assert r.status_code == 200 and r.json()["applied"]
    assert _four(client) == before


def test_restore_of_later_application_still_counts(client):
    """備份裡的送審時間晚於上一筆結束（另一台後來又送的）＝新的一次，照算。"""
    _imp(client, _batch1(), "a.xlsx")
    _mark(client, _ids(client)[H], "展延送審中")
    _mark(client, _ids(client)[H], "處理中")
    _mark(client, _ids(client)[H], "例外送審中")
    data = client.get("/api/cases/backup").json()
    _mark(client, _ids(client)[H], "處理中")
    for it in data["items"]:
        it["status_changed_at"] = "2099-01-01T00:00:00"
    assert _stats(client)["total"] == 2
    client.post("/api/cases/restore", json={"data": data, "apply": True, "overwrite": True})
    assert _stats(client)["total"] == 3
