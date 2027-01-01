"""申請統計（V2.115）：送審中分頁的「累計申請／已核准／其他／還在等(7、8～14、超過 14 天)」。
從操作紀錄回推，不新增資料表；還在等＝送審中清單（同一批數字），超過 14 天＝送審逾時。"""
import datetime as dt

from sqlalchemy import select

from webvuln.models import AuditLog, Case
from tests.test_submitted import _batch1, _f, _imp, _ids, _mark, d


def _rep(client):
    return client.get("/api/report").json()


def test_counts_and_history(client, session):
    _imp(client, _batch1(), "a.xlsx")
    ids = _ids(client)
    r0 = _rep(client)
    assert r0["apply_stats"]["total"] == 0 and r0["approved_list"] == []

    _mark(client, ids["10.40.0.1"], "例外送審中")
    _mark(client, ids["10.40.0.1"], "例外送審中", set_note=True, note="同值重存不重算")
    _mark(client, ids["10.40.0.2"], "展延送審中")
    _mark(client, ids["10.40.0.5"], "展延送審中")
    _mark(client, ids["10.40.0.5"], "處理中")            # 送審中被拿掉 → 其他（撤回）
    st = _rep(client)["apply_stats"]
    assert (st["total"], st["waiting"], st["approved"], st["cancelled"]) == (3, 2, 0, 1)

    b2 = _batch1()
    b2[0] = _f(1, remediation_due=d(10), exception_due=d(120), remark="例外管理(iForm_123)")   # 核准
    b2[1] = _f(2, remediation_due=d(-5), close_status="已結案")                               # 結案
    _imp(client, b2, "b.xlsx")
    r = _rep(client)
    st = r["apply_stats"]
    assert (st["total"], st["waiting"], st["approved"], st["closed"], st["cancelled"]) == (3, 0, 1, 1, 1)
    assert [x["host"] for x in r["approved_list"]] == ["10.40.0.1"]
    ap = r["approved_list"][0]
    assert ap["apply_type"] == "例外" and ap["apply_days"] == 0 and ap["submit_at"] and ap["done_at"]
    assert {x["apply_result"] for x in r["apply_other_list"]} == {"closed", "cancel"}
    assert st["avg_days"] == 0 and st["max_days"] == 0

    # 撤回過的同一筆再送一次＝第二次申請
    _mark(client, _ids(client)["10.40.0.5"], "展延送審中")
    st = _rep(client)["apply_stats"]
    assert st["total"] == 4 and st["waiting"] == 1 and st["w7"] == 1


def test_wait_buckets_match_stale(client, session):
    _imp(client, _batch1(), "a.xlsx")
    ids = _ids(client)
    for h in ("10.40.0.1", "10.40.0.2", "10.40.0.5"):
        _mark(client, ids[h], "展延送審中")
    now = dt.datetime.now()
    ages = {"10.40.0.1": 3, "10.40.0.2": 10, "10.40.0.5": 20}
    for c in session.execute(select(Case)).scalars().all():
        if c.host in ages:
            c.status_changed_at = now - dt.timedelta(days=ages[c.host])
    session.commit()
    r = _rep(client)
    st = r["apply_stats"]
    assert (st["w7"], st["w14"], st["wov"]) == (1, 1, 1)
    assert st["wov"] == r["submitted_stale_count"]
    assert st["waiting"] == r["submitted_count"] == st["w7"] + st["w14"] + st["wov"]


def test_department_scope(client):
    fs = _batch1() + [_f(9, department="應用系統部", remediation_due=d(10))]
    _imp(client, fs, "a.xlsx")
    ids = _ids(client)
    _mark(client, ids["10.40.0.9"], "展延送審中")
    _mark(client, ids["10.40.0.9"], "處理中")
    other = client.get("/api/report", params={"department": "資訊架構部"}).json()
    assert other["apply_stats"]["total"] == 0
    mine = client.get("/api/report", params={"department": "應用系統部"}).json()
    assert mine["apply_stats"]["cancelled"] == 1


def test_bad_audit_detail_ignored(client, session):
    _imp(client, _batch1(), "a.xlsx")
    ids = _ids(client)
    _mark(client, ids["10.40.0.1"], "展延送審中")
    k = next(c.vuln_key for c in session.execute(select(Case)).scalars().all() if c.host == "10.40.0.1")
    session.add(AuditLog(username="x", action="set_overlay", target="vuln:" + k, detail="not a dict ("))
    session.commit()
    assert _rep(client)["apply_stats"]["total"] == 1


def test_total_does_not_drop_when_row_removed(client):
    """資安把結案列從 Excel 移走，累計不能往下掉（審查 #2）。"""
    _imp(client, _batch1(), "a.xlsx")
    _mark(client, _ids(client)["10.40.0.2"], "展延送審中")
    b2 = _batch1()
    b2[1] = _f(2, remediation_due=d(-5), close_status="已結案")
    _imp(client, b2, "b.xlsx")
    assert _rep(client)["apply_stats"]["closed"] == 1
    _imp(client, [x for x in _batch1() if x["host"] != "10.40.0.2"], "c.xlsx")
    r = _rep(client)
    assert r["apply_stats"]["total"] == 1 and r["apply_stats"]["closed"] == 1
    assert r["apply_other_list"][0]["host"] == "10.40.0.2" and r["apply_other_list"][0]["readonly"] is True


def test_renewal_while_approved_counts_as_waiting(client):
    """已在有效例外期、又送續申請：不在送審中清單，但要算還在等（審查 #1）。"""
    _imp(client, _batch1(), "a.xlsx")
    _mark(client, _ids(client)["10.40.0.4"], "例外送審中")
    r = _rep(client)
    st = r["apply_stats"]
    assert st["waiting"] == 1 and st["renewal"] == 1 and st["total"] == 1
    assert r["apply_wait_list"][0]["renewal"] is True


def test_switch_type_while_pending_is_one_application(client):
    _imp(client, _batch1(), "a.xlsx")
    fid = _ids(client)["10.40.0.1"]
    _mark(client, fid, "展延送審中")
    _mark(client, fid, "例外送審中")
    b2 = _batch1()
    b2[0] = _f(1, remediation_due=d(10), exception_due=d(120), remark="例外管理(iForm_123)")
    _imp(client, b2, "b.xlsx")
    r = _rep(client)
    assert r["apply_stats"]["total"] == 1 and r["approved_list"][0]["apply_type"] == "例外"


def test_mail_path_skips_stats(session):
    from webvuln import query
    assert query.weekly_report(session, with_apply_stats=False)["apply_stats"] is None


def test_view_scope_does_not_leak_other_department_history(client, session):
    """部門窗口只看得到自己部門的歷史申請（Antigravity 檢核 #1）。"""
    from webvuln import access, query
    fs = _batch1() + [_f(9, department="應用系統部", remediation_due=d(10))]
    _imp(client, fs, "a.xlsx")
    _mark(client, _ids(client)["10.40.0.9"], "展延送審中")
    _imp(client, [x for x in fs if x["host"] != "10.40.0.9"], "b.xlsx")   # 那列從 Excel 消失（只剩歷史）
    tok = query.VIEW_SCOPE.set(access.Scope(depts=frozenset(["資訊架構部"])))
    try:
        st = query.weekly_report(session)["apply_stats"]
    finally:
        query.VIEW_SCOPE.reset(tok)
    assert st["total"] == 0
    tok = query.VIEW_SCOPE.set(access.Scope(depts=frozenset(["應用系統部"])))
    try:
        st = query.weekly_report(session)["apply_stats"]
    finally:
        query.VIEW_SCOPE.reset(tok)
    assert st["total"] == 1 and st["gone"] == 1


def test_renewal_not_auto_resolved_when_excel_unchanged(client, session):
    """有效例外期內送續申請，下一批 Excel 沒變＝資安還沒核准，不能自動解除（Antigravity 檢核 #4）。"""
    _imp(client, _batch1(), "a.xlsx")
    _mark(client, _ids(client)["10.40.0.4"], "例外送審中")
    _imp(client, _batch1(), "b.xlsx")
    r = _rep(client)
    assert r["apply_stats"]["waiting"] == 1 and r["apply_stats"]["approved"] == 0
    b3 = _batch1()
    b3[3] = _f(4, remediation_due=d(-10), exception_due=d(200), remark="例外管理(iForm_9)")   # 資安核准、到期日延長
    _imp(client, b3, "c.xlsx")
    r = _rep(client)
    assert r["apply_stats"]["waiting"] == 0 and r["apply_stats"]["approved"] == 1


def test_resave_same_progress_does_not_log_progress(client, session):
    """只改備註、進度沒變：操作紀錄不記 progress（裁判判定），申請統計不會多出假的送審日。"""
    _imp(client, _batch1(), "a.xlsx")
    fid = _ids(client)["10.40.0.1"]
    _mark(client, fid, "展延送審中")
    n0 = len([a for a in session.execute(select(AuditLog)).scalars().all() if "progress" in (a.detail or "")])
    _mark(client, fid, "展延送審中", set_note=True, note="只改備註")
    n1 = len([a for a in session.execute(select(AuditLog)).scalars().all() if "progress" in (a.detail or "")])
    assert n1 == n0
