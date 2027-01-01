"""W32-E：系統記住「來源是誰時，管理員改成誰」（owner_pins）。

使用者原話：來源還是 DBA → 應該是管理員改過的那個人；來源有新名字才換。
"""
from __future__ import annotations

import pytest
from sqlalchemy import select

from webvuln import casebackup, cases, changes, importer, query
from webvuln.models import AuditLog, Case, Finding, Transfer, TransferItem
from webvuln.schemas import FindingIn, ImportIn


def _imp(s, *rows):
    """rows＝(host, owner[, department])；host h2 是不動的陪襯列。"""
    fs = [FindingIn(host=r[0], plugin_id="p1", sheet_key="s", owner=r[1],
                    department=r[2] if len(r) > 2 else "甲部", close_status="未結案") for r in rows]
    return importer.create_batch(s, ImportIn(findings=fs))


def _one(s, owner, dept="甲部"):
    return _imp(s, ("h1", owner, dept), ("h2", "DBA"))


def _f(s, host="h1"):
    s.expire_all()
    return s.execute(select(Finding).where(Finding.batch_id == query.latest_batch(s).id,
                                           Finding.host == host)).scalars().first()


def _case(s, host="h1"):
    return s.execute(select(Case).where(Case.vuln_key == cases.key_str(_f(s, host)))).scalars().first()


def _start(s, source="DBA", to="某甲"):
    _one(s, source)
    cases.set_owner(s, _f(s).id, to)


def test_back_to_remembered_source(session):
    _start(session)
    _one(session, "某乙")
    assert _f(session).owner == "某乙" and _case(session).owner_override is None
    _one(session, "DBA")
    assert _f(session).owner == "某甲" and _case(session).owner_override == "某甲"
    logs = [a.detail for a in session.execute(select(AuditLog).where(
        AuditLog.action == cases.FOLLOW_UNDO_ACTION)).scalars()]
    assert len(logs) == 1 and "某乙" in logs[0] and "某甲" in logs[0] and "DBA" in logs[0]


def test_delete_batch_then_reimport_keeps_memory(session):
    _one(session, "DBA")
    b = _one(session, "某乙")
    cases.set_owner(session, _f(session).id, "某甲")
    changes.delete_batch(session, b.id)
    _one(session, "某乙")
    assert _f(session).owner == "某甲"


def test_old_file_then_right_file(session):
    _one(session, "DBA")
    _one(session, "某乙")
    cases.set_owner(session, _f(session).id, "某甲")
    _one(session, "DBA")
    assert _f(session).owner == "DBA"
    _one(session, "某乙")
    assert _f(session).owner == "某甲"


def test_clear_forgets_only_that_source(session):
    _start(session)
    _one(session, "某乙")
    cases.set_owner(session, _f(session).id, "某丙")
    cases.set_owner(session, _f(session).id, "")
    assert _f(session).owner == "某乙"
    _one(session, "DBA")
    assert _f(session).owner == "某甲"
    _one(session, "某乙")
    assert _f(session).owner == "某乙"


def test_department_travels_with_owner(session):
    _one(session, "DBA")
    cases.set_overlay(session, _f(session).id, {"owner": "某甲", "department": "乙部"})
    _one(session, "某丙", "丙部")
    assert (_f(session).owner, _f(session).department) == ("某丙", "丙部")
    assert _case(session).department_override is None
    _one(session, "DBA")
    assert (_f(session).owner, _f(session).department) == ("某甲", "乙部")


def test_department_only_override_untouched(session):
    _one(session, "DBA")
    cases.set_overlay(session, _f(session).id, {"department": "乙部"})
    _one(session, "某丙")
    assert (_f(session).owner, _f(session).department) == ("某丙", "乙部")


def test_upgrade_same_file_changes_nothing(session):
    """升版前的指定值沒有記憶：用最新一批的來源原值建立，同一份檔重匯零變動。"""
    _start(session)
    c = _case(session)
    c.owner_pins = None
    session.commit()
    _one(session, "DBA")
    assert _f(session).owner == "某甲"
    assert not session.execute(select(AuditLog).where(AuditLog.action.in_(
        (cases.FOLLOW_SOURCE_ACTION, cases.FOLLOW_UNDO_ACTION)))).scalars().all()
    assert set(_case(session).owner_pins) == {"dba"}


def _intel(owner, no):
    return FindingIn(sheet_key="10-外部威脅情資", owner=owner, department="甲部", close_status="未結案",
                     raw={"外部情資": "X", "資產名稱": "srv", "備考": no})


def _rows(s, *rows):
    importer.create_batch(s, ImportIn(findings=[_intel(*r) for r in rows]))
    s.expire_all()
    return {f.raw["備考"]: f for f in s.execute(select(Finding).where(
        Finding.batch_id == query.latest_batch(s).id)).scalars()}


@pytest.fixture
def v2(session):
    from webvuln import rowkey
    from webvuln.models import AppSetting
    session.add(AppSetting(key=rowkey.MIGRATION_FLAG, value="{}"))
    session.commit()
    return session


def test_same_key_rows_swapped_follow_source_name(v2):
    got = _rows(v2, ("DBA", "1"), ("網管", "2"))
    cases.set_owner(v2, got["1"].id, "某甲")
    for order in ([("網管", "2"), ("DBA", "1")], [("DBA", "1"), ("網管", "2")], [("網管", "2"), ("DBA", "1")]):
        got = _rows(v2, *order)
        assert (got["1"].owner, got["2"].owner) == ("某甲", "網管"), order


def test_same_name_rows_do_not_share_memory(v2):
    got = _rows(v2, ("DBA", "1"), ("DBA", "2"))
    cases.set_owner(v2, got["1"].id, "某甲")
    got = _rows(v2, ("DBA", "1"), ("DBA", "2"))
    assert (got["1"].owner, got["2"].owner) == ("某甲", "DBA")


def test_bulk_owner_change_does_not_reload_whole_batch(v2, monkeypatch):
    """同主機多列批次改負責人：每筆只准讀同組那幾列，不准整批重讀（W77，公司七千多列會慢十倍）。"""
    fs = [FindingIn(host="h%d" % (i // 2), plugin_id="p1", sheet_key="s", owner="DBA", department="甲部",
                    close_status="未結案") for i in range(200)]
    b = importer.create_batch(v2, ImportIn(findings=fs))
    rows = {}
    for f in v2.execute(select(Finding).where(Finding.batch_id == b.id).order_by(Finding.id)).scalars():
        rows.setdefault(cases.key_str(f), []).append(f)
    ids = [r[0].id for r in list(rows.values())[:20]]   # 10 組、每組兩列都改（後改的那列走到同組比對）
    real, calls = cases.key_str, []
    monkeypatch.setattr(cases, "key_str", lambda f: calls.append(1) or real(f))
    for fid in ids:
        cases.set_overlay(v2, fid, {"owner": "某甲"}, commit=False, rows_by_key=rows)
    assert len(calls) < 200, len(calls)   # 整批重讀的話是 10 × 200 以上


def test_backup_carries_memory_and_old_backup_restores(session):
    _start(session)
    _one(session, "某乙")        # 目前跟著來源，指定值是空的，只剩記憶
    data = casebackup.export(session)
    it = next(x for x in data["items"] if x["owner_pins"])
    c = _case(session)
    c.owner_pins = None
    session.commit()
    assert casebackup.restore(session, data, apply=True)["applied"]
    assert _case(session).owner_pins == it["owner_pins"]
    old = dict(data, items=[{k: v for k, v in x.items() if k != "owner_pins"} for x in data["items"]])
    casebackup.restore(session, old, apply=True, overwrite=True)
    _one(session, "DBA")
    assert _f(session).owner == "某甲"


def test_batch_undo_forgets_what_it_taught(session):
    from webvuln import batchedit
    from webvuln.models import BatchEdit
    _one(session, "DBA")
    f = _f(session)
    key = cases.key_str(f)
    b = batchedit.new_batch(session, "boss", "overlay", "x")
    before = batchedit.state(session, f)
    cases.set_overlay(session, f.id, {"owner": "某甲"}, commit=False)
    session.flush()
    batchedit.add_item(session, b, f, before, batchedit.state(session, f))
    session.commit()
    _one(session, "某乙")
    r = batchedit.undo(session, session.get(BatchEdit, b.id), "boss", {key: [_f(session)]}, lambda x: True, None,
                       may_reassign=True)
    assert r["reverted"] == 1, r
    _one(session, "DBA")
    assert _f(session).owner == "DBA"


def test_transfer_synced_drops_memory_and_delete_restores_it(session):
    _start(session)
    c = _case(session)
    pins = dict(c.owner_pins)
    t = Transfer(to_owner="某甲", to_department="甲部", reason="x")
    session.add(t)
    session.flush()
    session.add(TransferItem(transfer_id=t.id, vuln_key=c.vuln_key, status="applied", excel_owner="DBA",
                             excel_department="甲部", origin_owner="DBA", origin_department="甲部"))
    session.commit()
    b = _one(session, "某甲")     # Excel 追上轉單
    assert _case(session).owner_override is None and not _case(session).owner_pins
    changes.delete_batch(session, b.id)
    assert _case(session).owner_override == "某甲" and _case(session).owner_pins == pins


def test_compare_shows_what_was_on_screen(session):
    _start(session)
    b = _one(session, "某乙")
    from webvuln.models import FindingChange
    got = session.execute(select(FindingChange).where(
        FindingChange.batch_id == b.id, FindingChange.field == "owner")).scalars().all()
    assert [(x.old, x.new) for x in got] == [("某甲", "某乙")]


def test_undo_without_reassign_right_keeps_memory(session):
    """沒有改派權的人按整批復原：備註收回、記憶留著；之後刪掉匯錯的批，指定的人回得來。"""
    from webvuln import batchedit
    from webvuln.models import BatchEdit
    _one(session, "DBA")
    f = _f(session)
    key = cases.key_str(f)
    b = batchedit.new_batch(session, "boss", "overlay", "x")
    before = batchedit.state(session, f)
    cases.set_overlay(session, f.id, {"owner": "某甲", "note": "n"}, commit=False)
    session.flush()
    batchedit.add_item(session, b, f, before, batchedit.state(session, f))
    session.commit()
    bad = _one(session, "某乙")
    batchedit.undo(session, session.get(BatchEdit, b.id), "u", {key: [_f(session)]}, lambda x: True, None,
                   may_reassign=False)
    assert _case(session).track_note is None
    changes.delete_batch(session, bad.id)
    assert _f(session).owner == "某甲"
