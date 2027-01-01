"""W32-C／W32-E：重匯時，來源負責人換成新名字就跟著換；沒換、或回到記得的來源就用系統上改過的。"""
from __future__ import annotations

from sqlalchemy import select

from webvuln import cases, changes, identity, importer, query
from webvuln.models import AuditLog, Case, DirectoryEntry, Finding, Transfer, TransferItem
from webvuln.schemas import FindingIn, ImportIn


def _imp(s, *rows):
    return importer.create_batch(s, ImportIn(findings=[
        FindingIn(host=h, plugin_id=p, sheet_key="s", owner=o, department="甲部", close_status="未結案")
        for h, p, o in rows]))


def _f(s, host="h1"):
    return s.execute(select(Finding).where(Finding.batch_id == query.latest_batch(s).id,
                                           Finding.host == host)).scalars().first()


def _case(s, host="h1"):
    return s.execute(select(Case).where(Case.vuln_key == cases.key_str(_f(s, host)))).scalars().first()


def _start(s, source="DBA", to="某甲"):
    _imp(s, ("h1", "p1", source), ("h2", "p2", "DBA"))
    cases.set_owner(s, _f(s).id, to)


def _logs(s):
    return s.execute(select(AuditLog).where(AuditLog.action == cases.FOLLOW_SOURCE_ACTION)
                     .order_by(AuditLog.id)).scalars().all()


def _one(s, owner):
    return _imp(s, ("h1", "p1", owner), ("h2", "p2", "DBA"))


def test_same_source_keeps_override(session):
    _start(session)
    _one(session, "DBA")
    _one(session, "DBA")
    assert _f(session).owner == "某甲" and _case(session).owner_override == "某甲"
    assert not _logs(session)


def test_new_source_name_follows_and_logs(session):
    _start(session)
    b = _one(session, "某乙")
    assert _f(session).owner == "某乙"
    c = _case(session)
    assert (c.owner_override, c.owner_excel, c.owner) == (None, "某乙", "某乙")
    log, = _logs(session)
    assert log.username == "系統" and log.target == "vuln:" + c.vuln_key
    assert "某甲" in log.detail and "某乙" in log.detail and str(b.id) in log.detail
    assert _f(session, "h2").owner == "DBA"


def test_blank_source_keeps_then_compares_with_last_name(session):
    _start(session)
    _one(session, "")
    assert _f(session).owner == "某甲"
    _one(session, "DBA")   # 空白之後回到原名：不算換人
    assert _f(session).owner == "某甲"
    _one(session, None)
    _one(session, "某乙")
    assert _f(session).owner == "某乙"


def test_writing_differences_are_not_a_change(session):
    _start(session, source="DBA Team")
    for v in ("DBA　Team", "  DBA  Team ", "ＤＢＡ Ｔｅａｍ", "dba team"):
        _one(session, v)
        assert _f(session).owner == "某甲", v
    _imp(session, ("h3", "p3", "王 大明 AMY"))
    cases.set_owner(session, _f(session, "h3").id, "某甲")
    _imp(session, ("h3", "p3", "王大明"))
    assert _f(session, "h3").owner == "某甲"


def test_switch_then_switch_back(session):
    _start(session)
    _one(session, "某乙")
    _one(session, "DBA")
    assert _f(session).owner == "某甲" and _case(session).owner_override == "某甲"   # W32-E：回到記得的來源


def test_source_blank_from_start_then_named(session):
    _start(session, source="")
    _one(session, "")
    assert _f(session).owner == "某甲"
    _one(session, "某乙")
    assert _f(session).owner == "某乙"


def test_no_baseline_keeps(session):
    """沒有任何舊批、也沒有記下原值的舊資料：不可誤清。"""
    _imp(session, ("h2", "p2", "DBA"))
    session.add(Case(vuln_key="|".join(query.vuln_key(Finding(sheet_key="s", plugin_id="p1", host="h1"))),
                     sheet_key="s", plugin_id="p1", host="h1", owner_override="某甲", status=""))
    session.commit()
    _one(session, "某乙")
    assert _f(session).owner == "某甲"


def test_no_history_uses_recorded_original(session):
    _imp(session, ("h2", "p2", "DBA"))
    session.add(Case(vuln_key="|".join(query.vuln_key(Finding(sheet_key="s", plugin_id="p1", host="h1"))),
                     sheet_key="s", plugin_id="p1", host="h1", owner_override="某甲", owner_excel="DBA",
                     status=""))
    session.commit()
    _one(session, "某乙")
    assert _f(session).owner == "某乙"


def test_employee_id_and_department_follow_the_person(session):
    session.add(DirectoryEntry(kind="person", chinese_name="某甲", employee_id="E001", enabled=True))
    session.commit()
    _start(session)
    cases.set_overlay(session, _f(session).id, {"department": "乙部"})
    assert _case(session).owner_emp is None or _case(session).owner_emp == "E001"
    c = _case(session)
    identity.write_owner(c, c.owner_override, "E001", "某甲")
    session.commit()
    _one(session, "某乙")
    c = _case(session)
    assert (c.owner_override, c.owner_emp, c.owner_emp_for) == (None, None, None)
    assert c.department_override is None and _f(session).department == "甲部"   # W32-E：部門跟著人走
    assert _f(session).owner_emp is None


def test_transferred_not_touched(session):
    _start(session)
    c = _case(session)
    t = Transfer(to_owner="某甲", to_department="甲部", reason="x")
    session.add(t)
    session.flush()
    session.add(TransferItem(transfer_id=t.id, vuln_key=c.vuln_key, status="applied",
                             excel_owner="DBA", excel_department="甲部",
                             origin_owner="DBA", origin_department="甲部"))
    session.commit()
    _one(session, "某乙")
    assert _f(session).owner == "某甲" and _case(session).owner_override == "某甲"
    assert not _logs(session)


def test_delete_latest_batch_restores(session):
    _start(session)
    c = _case(session)
    identity.write_owner(c, c.owner_override, "E001", "某甲")
    session.commit()
    bad = _one(session, "某乙")
    changes.delete_batch(session, bad.id)
    session.expire_all()
    c = _case(session)
    assert (c.owner_override, c.owner_emp, c.owner_excel) == ("某甲", "E001", "DBA")
    assert _f(session).owner == "某甲"
    _one(session, "某乙")   # 重匯同一批：結果一樣
    assert _f(session).owner == "某乙"
    _one(session, "某乙")
    assert _f(session).owner == "某乙" and len(_logs(session)) == 2


def test_delete_latest_after_new_manual_value_keeps_it(session):
    _start(session)
    bad = _one(session, "某乙")
    cases.set_owner(session, _f(session).id, "某丙")
    changes.delete_batch(session, bad.id)
    session.expire_all()
    # W32-E：刪掉後來源是 DBA → 當初為 DBA 改的某甲；對某乙改的某丙記著，重匯某乙就回來
    assert _case(session).owner_override == "某甲" and _f(session).owner == "某甲"
    _one(session, "某乙")
    assert _f(session).owner == "某丙"


def test_delete_older_batch(session):
    _start(session)
    bad = _one(session, "某乙")
    _one(session, "DBA")
    changes.delete_batch(session, bad.id)   # 最新批回到原本的來源名字 → 補回
    session.expire_all()
    assert _case(session).owner_override == "某甲" and _f(session).owner == "某甲"


def test_delete_older_then_latest(session):
    _start(session)
    first = _one(session, "某乙")
    second = _one(session, "某乙")
    changes.delete_batch(session, first.id)   # 最新批仍是新名字 → 先不補，記到最新批
    session.expire_all()
    assert _case(session).owner_override is None and _f(session).owner == "某乙"
    changes.delete_batch(session, second.id)
    session.expire_all()
    assert _case(session).owner_override == "某甲" and _f(session).owner == "某甲"


def test_change_records_match(session):
    _start(session)
    b = _one(session, "某乙")
    from webvuln.models import FindingChange
    got = session.execute(select(FindingChange).where(
        FindingChange.batch_id == b.id, FindingChange.field == "owner")).scalars().all()
    assert [(x.old, x.new) for x in got] == [("某甲", "某乙")]   # 舊值＝畫面上原本的人


def test_source_catches_up_keeps_value_and_employee_id(session):
    _start(session)
    c = _case(session)
    c.owner_emp, c.owner_emp_for = "E001", "某甲"
    session.commit()
    _one(session, "某甲")
    c = _case(session)
    assert (c.owner_override, c.owner_emp) == ("某甲", "E001") and not _logs(session)
    _one(session, "某乙")
    assert _f(session).owner == "某乙"


def test_batch_undo_after_follow(session):
    from webvuln import batchedit
    from webvuln.models import BatchEdit, BatchEditItem
    _imp(session, ("h1", "p1", "DBA"), ("h2", "p2", "DBA"))
    f = _f(session)
    key = cases.key_str(f)
    b = batchedit.new_batch(session, "boss", "overlay", "x")
    before = batchedit.state(session, f)
    cases.set_overlay(session, f.id, {"owner": "某甲", "note": "備註"}, commit=False)
    session.flush()
    batchedit.add_item(session, b, f, before, batchedit.state(session, f))
    session.commit()
    bad = _one(session, "某乙")
    rows = {key: [_f(session)]}
    r = batchedit.undo(session, session.get(BatchEdit, b.id), "boss", rows, lambda x: True, None, may_reassign=True)
    assert r["reverted"] == 1, r
    c = _case(session)
    assert (c.owner_override, c.track_note) == (None, None) and _f(session).owner == "某乙"
    changes.delete_batch(session, bad.id)   # 批次修改已復原：刪批不可把某甲補回來
    session.expire_all()
    assert _case(session).owner_override is None and _f(session).owner == "DBA"
