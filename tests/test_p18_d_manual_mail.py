"""P18 工作單 D：手動寄信（催辦、週報、email-test）接上寄信輪次狀態機，加查詢端點（設計 2.6、2.9、2.11～2.15）。

測試名開頭 nXX＝設計第 6 節驗收編號。全程假 SMTP，絕不真的寄信；遇忙用第二條連線持 BEGIN IMMEDIATE。"""
from __future__ import annotations

import datetime as dt
import smtplib
import sqlite3
import types
import uuid

import pytest
from sqlalchemy import select, update
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from test_p18_c_auto_mail import (  # noqa: F401 - fixture 要匯入到本模組 pytest 才看得到
    FakeSMTP, Killed, _runs, _states, factory, fast_busy, lock, smtp)
from webvuln import appsettings, automail, config, importer, mailer, mailrun, query, security, weekly
from webvuln.models import MailLog, MailRun, User
from webvuln.schemas import FindingIn, ImportIn

CFG = {"enabled": True, "smtp_host": "relay.test", "from_default": "sys@corp.test"}
ANON = types.SimpleNamespace(username="(未登入)", email=None)   # 與匿名請求同一身分
MAIL_BUSY = "系統忙碌：信件可能已經寄出，請先到寄送紀錄確認，不要直接重寄"


def _user(db, username, name, dept, role=config.ROLE_USER, weekly_on=False, email=True):
    db.add(User(username=username, display_name=name, department=dept, role=role, is_active=True,
                email=("%s@corp.test" % username) if email else None, weekly_report=weekly_on))


@pytest.fixture
def data(session):
    """甲部三位負責人（筆數 3、2、1，寄送順序固定）、乙部一位（工作表 s2）；甲乙丙三個部門窗口開週報。"""
    findings = []
    for owner, dept, n, sheet in (("甲一", "甲部", 3, "s1"), ("甲二", "甲部", 2, "s1"),
                                  ("甲三", "甲部", 1, "s1"), ("乙一", "乙部", 1, "s2")):
        findings += [FindingIn(host="%s-%d" % (owner, i), plugin_id="p", sheet_key=sheet, severity="High",
                               owner=owner, department=dept, remediation_due="2020-01-01", close_status="未結案")
                     for i in range(n)]
    importer.create_batch(session, ImportIn(findings=findings))
    for i, (name, dept) in enumerate((("甲一", "甲部"), ("甲二", "甲部"), ("甲三", "甲部"), ("乙一", "乙部"))):
        _user(session, "u%d" % (i + 1), name, dept)
    for i, dept in enumerate(("甲部", "乙部", "丙部")):
        _user(session, "w%d" % (i + 1), "窗口%d" % (i + 1), dept, config.ROLE_DEPT_ADMIN, weekly_on=True)
    session.commit()
    appsettings.set_email_config(session, CFG)
    return session


def _cfg(db):
    return appsettings.get_email_config(db)


def _latest(db, kind="reminders"):
    runs = _runs(db, kind=kind)
    return runs[-1].id if runs else None


def _post(client, db, rid=None, expected="latest", params="", **body):
    body.setdefault("request_id", rid or uuid.uuid4().hex)
    body["expected_last_run_id"] = _latest(db) if expected == "latest" else expected
    return client.post("/api/send-reminders" + params, json=body)


def _post_weekly(client, db, rid=None, expected="latest", params=""):
    body = {"request_id": rid or uuid.uuid4().hex,
            "expected_last_run_id": _latest(db, "weekly") if expected == "latest" else expected}
    return client.post("/api/send-weekly" + params, json=body)


def _send_direct(db, rid=None, **kw):
    """不經端點直接寄（模擬程序中途被砍用）；身分與匿名請求相同。"""
    return mailer.send_plan(db, _cfg(db), ANON, request_id=rid or uuid.uuid4().hex, **kw)


def _kill_at(db, smtp, n, kind="reminders", rid=None):
    smtp.script = {n: Killed()}
    with pytest.raises(Killed):
        if kind == "reminders":
            _send_direct(db, rid=rid)
        else:
            mailer.send_weekly(db, _cfg(db), request_id=rid or uuid.uuid4().hex, by_user=ANON.username)
    db.rollback()
    smtp.script = {}
    return _runs(db, kind=kind)[-1]


def _age(db, run_id, minutes=31):
    db.rollback()
    db.execute(update(MailRun).where(MailRun.id == run_id)
               .values(heartbeat_at=dt.datetime.now() - dt.timedelta(minutes=minutes)))
    db.commit()


def _fake_lock(db, kind="reminders", dept="乙部", rid="other"):
    db.rollback()
    run = MailRun(kind=kind, lock_key=kind, request_id=rid, owner_token="x", heartbeat_at=dt.datetime.now(),
                  status="sending", scope_dept=dept, trigger="manual", by_user="someone")
    db.add(run)
    db.flush()
    run.root_run_id = run.id
    db.commit()
    return run.id


def _login(client, db, monkeypatch, username, dept, role=config.ROLE_DEPT_ADMIN):
    security.create_user(db, username, "pw12345", role=role, department=dept)
    monkeypatch.setattr(config, "NO_AUTH", False)
    client.post("/api/logout")
    assert client.post("/api/login", json={"username": username, "password": "pw12345"}).status_code == 200


def _lock_on_send(smtp, lock, n=1):
    smtp.script = {n: lambda: lock.hold() or {}}


# ── 13 防重複 ──
def test_n13_same_request_id_returns_result_without_resending(client, data, smtp):
    first = _post(client, data, rid="r1")
    assert first.status_code == 200, first.text
    again = _post(client, data, rid="r1", expected=None)   # 斷網重送帶舊的 expected，不得被當成 stale_view
    assert again.status_code == 200 and again.json()["replayed"] is True, again.text
    assert first.json()["replayed"] is False and again.json()["run_id"] == first.json()["run_id"]
    assert smtp.calls == 4 and len(_runs(data)) == 1


@pytest.mark.parametrize("change", ["owners", "sheet", "department"])
def test_n13_same_request_id_other_content_conflicts(client, data, smtp, change):
    assert _post(client, data, rid="r1").status_code == 200
    kw = {"owners": ["甲一"]} if change == "owners" else {"department": "甲部"} if change == "department" else {}
    r = _post(client, data, rid="r1", params="?sheet=s1" if change == "sheet" else "", **kw)
    assert r.status_code == 409 and r.json()["code"] == "request_conflict", r.text
    assert r.json()["run_id"] is None and smtp.calls == 4


def test_n13_same_request_id_other_person_or_kind_conflicts(client, data, smtp, monkeypatch):
    assert _post(client, data, rid="r1").status_code == 200
    _fake = _post_weekly(client, data, rid="r1")
    assert _fake.status_code == 409 and _fake.json()["code"] == "request_conflict", _fake.text
    _login(client, data, monkeypatch, "boss", None, config.ROLE_SUPER)
    r = _post(client, data, rid="r1")
    assert r.status_code == 409 and r.json()["code"] == "request_conflict", r.text
    assert smtp.calls == 4


def test_n13_two_tabs_second_gets_stale_view(client, data, smtp):
    assert _post(client, data, rid="tab1", expected=None).status_code == 200
    r = _post(client, data, rid="tab2", expected=None)
    assert r.status_code == 409 and r.json()["code"] == "stale_view", r.text
    assert r.json()["last_run_id"] == _latest(data) and smtp.calls == 4


@pytest.mark.parametrize("path,kwargs", [
    ("send-reminders", {"json": {}}),
    ("send-reminders", {"json": {"request_id": "a"}}),
    ("send-weekly", {}),
    ("send-weekly", {"json": {}}),
    ("send-weekly", {"json": {"expected_last_run_id": None}}),
])
def test_n13_old_page_without_request_id_is_400(client, data, smtp, path, kwargs):
    r = client.post("/api/" + path, **kwargs)
    assert r.status_code == 400 and r.json() == {"detail": "請重新整理網頁", "code": "need_reload"}, r.text
    assert smtp.calls == 0 and not _runs(data)


def test_n13_only_one_reminder_batch_company_wide(client, data, smtp, monkeypatch):
    held = _fake_lock(data, dept="乙部")
    _login(client, data, monkeypatch, "boss", "甲部")
    r = _post(client, data, expected=None)
    j = r.json()
    assert r.status_code == 409 and j["code"] == "in_progress", r.text
    assert j["detail"] == "有另一批催辦正在寄送" and j["run_id"] is None and set(j["counts"].values()) == {0}
    assert smtp.calls == 0 and [x.id for x in _runs(data)] == [held]


def test_n13_zero_sent_then_same_window_can_send_again(client, data, smtp):
    smtp.connect_error = OSError("refused")
    first = _post(client, data, rid="r1").json()
    assert first["can_new_request"] is True and first["sent"] == 0 and first["last_run_id"] == first["run_id"]
    smtp.connect_error = None
    r = _post(client, data, rid="r2", expected=first["last_run_id"])
    assert r.status_code == 200 and r.json()["sent"] == 4, r.text


def test_n13_partial_only_does_not_allow_new_request(client, data, smtp):
    smtp.script = {1: {"x@corp.test": (550, b"no")}}
    j = _post(client, data, owners=["甲一"]).json()
    assert (j["sent"], j["partial"], j["failed"], j["can_new_request"]) == (0, 1, 0, False), j


def test_n13_fallback_only_does_not_allow_new_request(client, data, smtp):
    data.execute(update(User).where(User.username == "u1").values(email=None))
    data.commit()
    j = _post(client, data, owners=["甲一"]).json()
    assert (j["sent"], j["fallback"], j["can_new_request"]) == (0, 1, False), j
    st = client.get("/api/mail-runs/%d" % j["run_id"]).json()
    assert (st["sent"], st["fallback"], st["can_new_request"]) == (0, 1, False), st


# ── 14 權限 ──
def test_n14_dept_window_sees_only_own_details(client, data, smtp, monkeypatch):
    all_dept = _post(client, data, rid="all").json()["run_id"]
    other = _post(client, data, rid="yi", department="乙部").json()["run_id"]
    weekly_id = _post_weekly(client, data, rid="wk").json()["run_id"]
    _login(client, data, monkeypatch, "boss", "甲部")
    # 部門窗口帶的 last_run_id 是「本部門或全部門」的最新一輪（預覽給的），不是別部門那輪
    own = _post(client, data, rid="own", expected=all_dept).json()["run_id"]

    items = {x["run_id"]: x for x in client.get("/api/mail-runs").json()["items"]}
    assert set(items) == {all_dept, own}
    assert "by" not in items[all_dept] and "error" not in items[all_dept] and "details" not in items[all_dept]
    assert items[all_dept]["sent"] == 4 and items[own]["by"] == "boss"

    assert "details" not in client.get("/api/mail-runs/%d" % all_dept).json()
    assert [d["owner"] for d in client.get("/api/mail-runs/%d" % own).json()["details"]] == ["甲一", "甲二", "甲三"]
    assert client.get("/api/mail-runs/%d" % other).status_code == 404
    assert client.get("/api/mail-runs/%d" % weekly_id).status_code == 404

    assert client.get("/api/mail-runs/by-request/own").json()["run_id"] == own
    for rid in ("all", "yi", "wk", "nothing"):     # 不是本人送出的一律查不到
        assert client.get("/api/mail-runs/by-request/" + rid).status_code == 404, rid

    pv = client.get("/api/send-reminders/preview").json()
    assert {x["run_id"] for x in pv["recent_runs"]} == {all_dept, own} and pv["last_run_id"] == own
    assert all("by" not in x for x in pv["recent_runs"] if x["run_id"] == all_dept)
    assert client.get("/api/send-weekly/status").status_code == 403


def test_n14_window_without_department_and_plain_user_see_nothing(client, data, smtp, monkeypatch):
    own = _post(client, data, department="甲部").json()["run_id"]
    _login(client, data, monkeypatch, "nodept", None)
    for url in ("/api/mail-runs", "/api/mail-runs/%d" % own):   # 沒設部門的窗口：W23 起一律 403（P20）
        assert client.get(url).status_code == 403, url
    _login(client, data, monkeypatch, "plain", "甲部", config.ROLE_USER)
    for url in ("/api/mail-runs", "/api/mail-runs/%d" % own, "/api/mail-runs/by-request/x"):
        assert client.get(url).status_code == 403, url


# ── 18 後端欄位 ──
def test_n18_midstop_reports_pending_and_uncertain(client, data, smtp):
    smtp.script = {2: smtplib.SMTPServerDisconnected("gone")}
    r = _post(client, data)
    j = r.json()
    assert r.status_code == 200, r.text
    assert (j["sent"], j["uncertain"], j["pending"], j["failed"], j["partial"]) == (1, 1, 2, 0, 0), j
    assert j["run_status"] == "aborted" and j["incomplete"] is True and j["is_stale"] is False
    assert [d["status"] for d in j["details"]] == ["ok", "uncertain", "pending", "pending"]
    assert [d["item_key"] for d in j["details"]] == ["甲一", "甲二", "甲三", "乙一"]
    assert smtp.calls == 2


def test_n18_mail_log_endpoint_has_run_id_and_id(client, data, smtp):
    run_id = _post(client, data).json()["run_id"]
    log = client.get("/api/mail-log").json()
    assert {x["run_id"] for x in log} == {run_id} and all(x["id"] for x in log)


# ── 19 催辦、週報解鎖（測試環境排程執行緒停用）──
@pytest.mark.parametrize("kind", ["reminders", "weekly"])
def test_n19_interrupted_batch_is_unlocked_by_next_post(client, data, smtp, kind):
    old = _kill_at(data, smtp, 2, kind)
    post = _post if kind == "reminders" else _post_weekly
    blocked = post(client, data)
    assert blocked.status_code == 409 and blocked.json()["code"] == "in_progress", blocked.text
    _age(data, old.id)
    r = post(client, data)
    assert r.status_code == 200, r.text
    assert [(x.status, x.lock_key) for x in _runs(data, kind=kind)] == [("interrupted", None), ("done", None)]


def test_n19_replay_of_stale_run_reconciles_first(client, data, smtp):
    old = _kill_at(data, smtp, 2, rid="r1")
    _age(data, old.id)
    r = _post(client, data, rid="r1")
    assert r.status_code == 200 and r.json()["replayed"] is True and r.json()["run_status"] == "interrupted", r.text
    assert smtp.calls == 2


# ── 21 三種 503 ──
@pytest.mark.parametrize("kind", ["reminders", "weekly"])
def test_n21_busy_before_open(client, data, smtp, lock, kind):
    post = _post if kind == "reminders" else _post_weekly
    body_expected = _latest(data, kind)
    data.rollback()
    lock.hold()
    r = post(client, data, expected=body_expected)
    lock.release()
    assert r.status_code == 503 and r.json()["code"] == "busy_before_send", r.text
    assert r.json()["run_id"] is None and smtp.calls == 0 and not _runs(data)


@pytest.mark.parametrize("kind", ["reminders", "weekly"])
def test_n21_busy_after_open_before_first_mail(client, data, smtp, lock, kind):
    post = _post if kind == "reminders" else _post_weekly
    smtp.noop_hook = lambda _calls: lock.hold()      # 探測連線時別人拿走寫鎖：寄前與收尾都寫不進去
    r = post(client, data)
    lock.release()
    assert r.status_code == 503 and r.json()["code"] == "busy_locked", r.text
    run = _runs(data, kind=kind)[0]
    assert r.json()["run_id"] == run.id and run.status == "sending" and run.lock_key == kind
    assert smtp.calls == 0 and set(_states(data, run.id)) == {"pending"}


@pytest.mark.parametrize("kind", ["reminders", "weekly"])
def test_n21_busy_after_send_started(client, data, smtp, lock, kind):
    post = _post if kind == "reminders" else _post_weekly
    _lock_on_send(smtp, lock)
    r = post(client, data)
    lock.release()
    total = 4 if kind == "reminders" else 3
    assert r.status_code == 503 and r.json()["code"] == "busy_after_send", r.text
    assert r.json()["detail"] == MAIL_BUSY + "（已寄 1、未寄 %d、不確定 0）" % (total - 1)
    assert r.json()["counts"] == {"sent": 1, "pending": total - 1, "uncertain": 0, "failed": 0, "in_flight": 0} and smtp.calls == 1


@pytest.mark.parametrize("started,code", [(False, "busy_before_send"), (True, "busy_after_send")])
def test_n21_email_test_busy(client, data, monkeypatch, started, code):
    def _locked(*a, **kw):
        if started:
            kw["hooks"].on_send_start()
        raise OperationalError("x", {}, sqlite3.OperationalError("database is locked"))

    monkeypatch.setattr(mailer, "send_test", _locked)
    r = client.post("/api/email-test", json={})
    assert r.status_code == 503 and r.json()["code"] == code, r.text


def test_n21_send_test_marks_send_started_before_sendmail(data, smtp):
    order = []
    smtp.script = {1: lambda: order.append("sendmail") or {}}
    hooks = types.SimpleNamespace(on_send_start=lambda: order.append("started"))
    assert mailer.send_test(_cfg(data), ANON, "me@corp.test", hooks=hooks)["ok"] is True
    assert order == ["started", "sendmail"]


# ── 21e 工作表範圍（後端）──
def test_n21e_sheet_is_recorded_and_interrupted_rows_exclude_other_sheets(client, data, smtp):
    smtp.script = {2: smtplib.SMTPServerDisconnected("gone")}
    j = _post(client, data, params="?sheet=s1").json()
    run = _runs(data)[0]
    assert run.scope_params == {"department": None, "sheet": "s1", "owners": None}
    assert [d["item_key"] for d in j["details"]] == ["甲一", "甲二", "甲三"]


def test_n21e_weekly_scope_params(client, data, smtp):
    assert _post_weekly(client, data, params="?sheet=s1&only=w2,w1").status_code == 200
    assert _runs(data, kind="weekly")[0].scope_params == {"sheet": "s1", "usernames": ["w1", "w2"]}


# ── 22b 命令列週報 ──
@pytest.fixture
def cli(factory, monkeypatch, capsys):
    monkeypatch.setattr(weekly, "SessionLocal", factory)
    monkeypatch.setattr(weekly, "init_db", lambda: None)

    def _run():
        code = weekly.main()
        return code, capsys.readouterr().out
    return _run


def test_n22b_cli_normal(data, smtp, cli):
    code, out = cli()
    assert code == 0 and "寄出 3" in out and out.count("已寄") >= 3 and "OK" not in out, out
    run = _runs(data, kind="weekly")[0]
    assert (run.trigger, run.by_user, run.status) == ("cli", "(每週排程)", "done")


def test_n22b_cli_lock_held(data, smtp, cli):
    _fake_lock(data, "weekly", None)
    code, out = cli()
    assert code == 2 and "另一批週報寄送中" in out and smtp.calls == 0, (code, out)


def test_n22b_cli_smtp_down(data, smtp, cli):
    smtp.connect_error = OSError("refused")
    code, out = cli()
    assert code == 1 and "失敗 3" in out and "連不到 SMTP 主機" in out, (code, out)


def test_n22b_cli_midstop(data, smtp, cli):
    smtp.script = {2: smtplib.SMTPServerDisconnected("gone")}
    code, out = cli()
    assert code == 1 and "不確定" in out and "未寄" in out and smtp.calls == 2, (code, out)


def test_n22b_cli_busy_after_send(data, smtp, cli, lock):
    _lock_on_send(smtp, lock)
    code, out = cli()
    lock.release()
    assert code == 1 and MAIL_BUSY in out, (code, out)


def test_n22b_cli_busy_before_send(data, smtp, cli, lock):
    data.rollback()
    lock.hold()
    code, out = cli()
    lock.release()
    assert code == 2 and "沒有寄出任何信件" in out and smtp.calls == 0, (code, out)


def test_n22b_cli_not_configured(data, smtp, cli):
    appsettings.set_email_config(data, dict(CFG, enabled=False))
    code, out = cli()
    assert code == 2 and "未執行" in out and not _runs(data), (code, out)


def test_n22b_cli_reconciles_stale_lock(data, smtp, cli):
    old = _fake_lock(data, "weekly", None)
    _age(data, old)
    code, out = cli()
    assert code == 0, (code, out)


# ── 22d 2.13 逐列（手動類）。列 1、3、9 在 n21，列 8 在 n18，列 13 在 n13／n14，列 15 在 n22h ──
def _row(data, j):
    run = _runs(data)[-1]
    return run.status, run.lock_key, _states(data, run.id)


def test_n22d_row2_busy_before_first_mail_but_finish_ok(client, data, smtp, monkeypatch):
    real = mailrun.before_send

    def _busy(*a, **kw):
        raise OperationalError("x", {}, sqlite3.OperationalError("database is locked"))

    monkeypatch.setattr(mailrun, "before_send", _busy)
    r = _post(client, data)
    monkeypatch.setattr(mailrun, "before_send", real)
    j = r.json()
    assert r.status_code == 200 and (j["incomplete"], j["can_new_request"], j["pending"]) == (True, True, 4), r.text
    assert _row(data, j) == ("aborted", None, ["pending"] * 4) and smtp.calls == 0


def test_n22d_row4_smtp_down_returns_structured_result(client, data, smtp):
    smtp.connect_error = OSError("refused")
    r = _post(client, data)
    j = r.json()
    assert r.status_code == 200 and (j["incomplete"], j["can_new_request"], j["failed"]) == (True, True, 4), r.text
    assert "連不到 SMTP 主機" in j["error"] and _row(data, j) == ("aborted", None, ["failed"] * 4)


def test_n22d_row5_smtp_down_and_finish_busy(client, data, smtp, lock, monkeypatch):
    def _factory(*a, **kw):
        lock.hold()
        raise OSError("refused")

    monkeypatch.setattr(smtplib, "SMTP", _factory)
    r = _post(client, data)
    lock.release()
    assert r.status_code == 503 and r.json()["code"] == "busy_locked", r.text
    assert _row(data, None) == ("sending", "reminders", ["pending"] * 4)


def test_n22d_row6_all_sent(client, data, smtp):
    j = _post(client, data).json()
    assert (j["sent"], j["incomplete"], j["can_new_request"], j["run_status"]) == (4, False, False, "done"), j
    assert _row(data, j) == ("done", None, ["ok"] * 4)


def test_n22d_row7_audit_busy_still_200(client, data, smtp, lock, monkeypatch):
    real = security.log_audit

    def _held(db, **kw):
        lock.hold()
        return real(db, **kw)

    monkeypatch.setattr(security, "log_audit", _held)
    r = _post(client, data)
    lock.release()
    assert r.status_code == 200 and r.json()["record_pending"] is True and r.json()["sent"] == 4, r.text


def test_n22d_row10_all_refused(client, data, smtp):
    smtp.script = {i: smtplib.SMTPRecipientsRefused({}) for i in range(1, 5)}
    j = _post(client, data).json()
    assert (j["failed"], j["sent"], j["incomplete"], j["can_new_request"]) == (4, 0, False, True), j


def test_n22d_row11_partial_refused(client, data, smtp):
    smtp.script = {1: {"x@corp.test": (550, b"no")}}
    j = _post(client, data).json()
    assert (j["sent"], j["partial"], j["failed"], j["incomplete"], j["can_new_request"]) == (3, 1, 0, False, False), j
    assert j["details"][0]["status"] == "partial" and "x@corp.test" in j["details"][0]["error"]


def test_n22d_row12_replay_while_in_progress(client, data, smtp):
    _kill_at(data, smtp, 2, rid="r1")
    r = _post(client, data, rid="r1")
    assert r.status_code == 409 and r.json()["code"] == "in_progress", r.text
    assert r.json()["counts"] == {"sent": 1, "pending": 2, "uncertain": 0, "failed": 0, "in_flight": 1}, r.text


# ── 22f 讀取端只回 is_stale、不改資料庫 ──
def test_n22f_read_endpoints_report_stale_without_writing(client, data, smtp):
    old = _kill_at(data, smtp, 2, rid="r1")
    wk = _kill_at(data, smtp, 1 + smtp.calls, "weekly", rid="w1")
    _age(data, old.id)
    _age(data, wk.id)

    def _snapshot():
        data.rollback()
        return (data.execute(select(MailRun.__table__).order_by(MailRun.id)).all(),
                data.execute(select(MailLog.__table__).order_by(MailLog.id)).all())

    before = _snapshot()
    listed = client.get("/api/mail-runs").json()["items"]
    assert [x["is_stale"] for x in listed] == [True, True]
    assert client.get("/api/mail-runs/%d" % old.id).json()["is_stale"] is True
    by = client.get("/api/mail-runs/by-request/r1").json()
    assert by["is_stale"] is True and by["can_new_request"] is False
    st = client.get("/api/send-weekly/status").json()
    assert st["last_run_id"] == wk.id and st["run"]["is_stale"] is True
    pv = client.get("/api/send-reminders/preview").json()
    assert pv["last_run_id"] == old.id and [x["is_stale"] for x in pv["recent_runs"]] == [True]
    assert _snapshot() == before


def test_n22f_weekly_status_never_sent(client, data):
    assert client.get("/api/send-weekly/status").json() == {"last_run_id": None, "run": None}


# ── 22g 2.15 標「改」「本版補」（催辦、週報）──
def test_n22g_rejected_continues_but_network_error_stops(client, data, smtp):
    smtp.script = {1: smtplib.SMTPRecipientsRefused({}), 2: OSError("boom")}
    j = _post(client, data).json()
    assert [d["status"] for d in j["details"]] == ["failed", "uncertain", "pending", "pending"], j
    assert smtp.calls == 2


def test_n22g_row_written_before_mail_and_no_write_means_no_send(data, smtp):
    seen = []
    smtp.script = {1: lambda: seen.append(_states(data, _latest(data))) or {}}
    _send_direct(data)
    assert seen == [["sending", "pending", "pending", "pending"]]


def test_n22g_kept_filters_cc_bcc_and_skip_reason(client, data, smtp):
    appsettings.set_email_config(data, dict(CFG, cc_self=True, copy_to="bak@corp.test"))
    data.execute(update(User).where(User.username == "u2").values(email=None))
    data.execute(update(User).where(User.username == "w1").values(email=None))
    data.commit()
    j = _post(client, data, owners=["甲一", "甲二"]).json()
    assert set(j) >= {"sent", "fallback", "skipped", "failed", "details", "record_pending"}
    assert (j["sent"], j["skipped"]) == (1, 1), j
    skip = [d for d in j["details"] if d["status"] == "skip"][0]
    assert skip["owner"] == "甲二" and skip["mode"] == "skip" and skip["to"] == "" and skip["error"]
    assert smtp.sent[0]["to"] == ["u1@corp.test", "sys@corp.test", "bak@corp.test"]


@pytest.mark.parametrize("patch,word", [({"enabled": False}, "啟用"), ({"smtp_host": ""}, "SMTP"),
                                        ({"from_default": ""}, "from_default")])
def test_n22g_config_missing_is_400_without_run(client, data, smtp, patch, word):
    appsettings.set_email_config(data, dict(CFG, **patch))
    for r in (_post(client, data), _post_weekly(client, data)):
        assert r.status_code == 400 and word in r.json()["detail"], r.text
    assert not _runs(data) and smtp.calls == 0


def test_n22g_weekly_only_skip_reason_and_compare_failure(client, data, smtp, monkeypatch):
    from webvuln import changes

    def _boom(*a, **kw):
        raise RuntimeError("compare")

    monkeypatch.setattr(changes, "compare", _boom)
    data.execute(update(User).where(User.username == "w2").values(email=None))
    data.commit()
    j = _post_weekly(client, data, params="?only=w1,w2").json()
    assert (j["sent"], j["skipped"], j["fallback"]) == (1, 1, 0), j
    by = {d["item_key"]: d for d in j["details"]}
    assert set(by) == {"w1", "w2"} and by["w1"]["owner"] == "窗口1" and by["w1"]["dept"] == "甲部"
    assert by["w2"]["status"] == "skip" and by["w2"]["error"] == "無信箱"


def test_n22g_weekly_smtp_down_returns_200(client, data, smtp):
    smtp.connect_error = OSError("refused")
    r = _post_weekly(client, data)
    assert r.status_code == 200 and r.json()["failed"] == 3 and r.json()["incomplete"] is True, r.text


# ── 22h 週報組信失敗 ──
def _break_report(monkeypatch, depts):
    real = query.weekly_report

    def _report(db, department=None, **kw):
        if department in depts:
            raise RuntimeError("組信壞了 " + department)
        return real(db, department=department, **kw)

    monkeypatch.setattr(query, "weekly_report", _report)


def test_n22h_one_person_fails_to_compose_others_are_sent(client, data, smtp, monkeypatch):
    _break_report(monkeypatch, {"乙部"})
    j = _post_weekly(client, data).json()
    assert (j["sent"], j["failed"], j["run_status"], j["incomplete"], j["can_new_request"]) == (
        2, 1, "done", False, False), j
    bad = [d for d in j["details"] if d["status"] == "failed"][0]
    assert bad["item_key"] == "w2" and "組信壞了" in bad["error"] and smtp.calls == 2


def test_n22h_all_fail_to_compose_never_connects(client, data, smtp, monkeypatch):
    _break_report(monkeypatch, {"甲部", "乙部", "丙部"})
    smtp.connect_error = AssertionError("不該連郵件主機")
    j = _post_weekly(client, data).json()
    assert (j["failed"], j["run_status"], j["incomplete"], j["can_new_request"]) == (3, "done", False, True), j


def test_n22h_cli_compose_failure_exit_1(data, smtp, cli, monkeypatch):
    _break_report(monkeypatch, {"乙部"})
    code, out = cli()
    assert code == 1 and "失敗" in out and smtp.calls == 2, (code, out)


def test_n22h_busy_while_composing_is_not_recorded_as_failed(client, data, smtp, monkeypatch):
    def _busy(*a, **kw):
        raise OperationalError("x", {}, sqlite3.OperationalError("database is locked"))

    monkeypatch.setattr(query, "weekly_report", _busy)
    r = _post_weekly(client, data)
    assert r.status_code == 503 and r.json()["code"] == "busy_before_send", r.text
    assert not _runs(data)


# ── F1 重送同一識別碼、對帳遇忙（獨立審查 M1）──
_POSTERS = {"reminders": _post, "weekly": _post_weekly}


def _replay_busy(client, db, smtp, lock, kind, post):
    """寄到第 2 封時程序被砍 → 心跳過期 → 寫入鎖被佔住時用同一個 request_id 重送。"""
    run = _kill_at(db, smtp, 2, kind=kind, rid="R1")
    _age(db, run.id)
    lock.hold()
    try:
        return run.id, post(client, db, rid="R1", expected=None)
    finally:
        lock.release()


@pytest.mark.parametrize("kind", ["reminders", "weekly"])
def test_f1_replay_busy_reconcile_reports_run_not_nothing_sent(client, data, smtp, lock, kind):
    run_id, r = _replay_busy(client, data, smtp, lock, kind, _POSTERS[kind])
    j = r.json()
    assert r.status_code == 409 and j["code"] == "in_progress" and j["is_stale"] is True, r.text
    assert j["run_id"] == run_id and "沒有寄出任何信件" not in j["detail"] and smtp.calls == 2
    h = client.get("/api/mail-runs/%d" % run_id).json()          # 筆數＝寄送紀錄的筆數（R11）
    assert j["counts"] == {"sent": h["sent"] + h["fallback"] + h["partial"], "pending": h["pending"],
                           "uncertain": h["uncertain"], "failed": h["failed"] - h["partial"], "in_flight": h["in_flight"]}
    assert j["counts"]["sent"] == 1
    later = _POSTERS[kind](client, data, rid="R1", expected=None)   # 鎖放掉後同一識別碼：回放，不重寄
    assert later.status_code == 200 and later.json()["replayed"] is True, later.text
    assert later.json()["run_status"] == "interrupted" and smtp.calls == 2


def test_f1_replay_busy_but_run_already_closed_returns_result(client, data, smtp, monkeypatch):
    """對帳遇忙的同時，別的程序剛好把那一輪收掉 → 200 回放。"""
    run = _kill_at(data, smtp, 2, rid="R1")
    _age(data, run.id)

    def _other_closed_then_busy(db, cfg, now):
        with Session(db.get_bind()) as other:
            other.execute(update(MailRun).where(MailRun.id == run.id).values(status="interrupted", lock_key=None))
            other.commit()
        raise OperationalError("UPDATE x", {}, sqlite3.OperationalError("database is locked"))

    monkeypatch.setattr(automail, "_reconcile", _other_closed_then_busy)
    r = _post(client, data, rid="R1", expected=None)
    assert r.status_code == 200 and r.json()["replayed"] is True, r.text
    assert r.json()["run_status"] == "interrupted" and r.json()["sent"] == 1 and smtp.calls == 2


# ── F2 停滯但還沒對帳的輪：寄送中那一封算不確定（第二輪審查 N1，設計 2.7、R11）──
def _numbers(v):
    """寄送紀錄的筆數換成 409 counts 的口徑。"""
    return {"sent": v["sent"] + v["fallback"] + v["partial"], "pending": v["pending"],
            "uncertain": v["uncertain"], "failed": v["failed"] - v["partial"], "in_flight": v["in_flight"]}


def _all_views(client, run_id, kind, rid="R1"):
    """查詢、用識別碼查、輪次清單三處。"""
    one = client.get("/api/mail-runs/%d" % run_id).json()
    by = client.get("/api/mail-runs/by-request/%s" % rid).json()
    listed = client.get("/api/mail-runs", params={"kind": kind}).json()
    listed = listed["items"]
    return [one, by, next(x for x in listed if x["run_id"] == run_id)]


@pytest.mark.parametrize("kind", ["reminders", "weekly"])
def test_f2_stale_unreconciled_run_counts_inflight_as_uncertain(client, data, smtp, lock, kind):
    run_id, r = _replay_busy(client, data, smtp, lock, kind, _POSTERS[kind])
    want = r.json()["counts"]
    assert (want["sent"], want["uncertain"]) == (1, 1), r.text
    assert "不確定 1" in r.json()["detail"]
    lock.hold()                                   # 仍未對帳：查詢端點不寫資料
    try:
        views = _all_views(client, run_id, kind)
    finally:
        lock.release()
    for v in views:
        assert v["run_status"] == "sending" and v["is_stale"] is True and _numbers(v) == want, v
    automail._reconcile(data, automail.get_settings(data), dt.datetime.now())
    for v in _all_views(client, run_id, kind):     # 對帳前後筆數不變
        assert v["run_status"] == "interrupted" and _numbers(v) == want, v


def test_f2_fresh_sending_run_counts_inflight_separately(client, data, smtp):
    run = _kill_at(data, smtp, 2, rid="R1")
    v = client.get("/api/mail-runs/%d" % run.id).json()
    assert v["is_stale"] is False and (v["sent"], v["uncertain"], v["pending"], v["in_flight"]) == (1, 0, 2, 1), v


# ── F2 同一識別碼重送自己那一批，訊息不可說「另一批」──
@pytest.mark.parametrize("kind,word", [("reminders", "這批催辦正在寄送"), ("weekly", "這批週報正在寄送")])
def test_f2_replay_of_own_batch_says_this_batch(client, data, smtp, kind, word):
    _kill_at(data, smtp, 2, kind=kind, rid="R1")
    j = _POSTERS[kind](client, data, rid="R1", expected=None).json()
    assert j["code"] == "in_progress" and j["detail"].startswith(word), j
    assert "另一批" not in j["detail"] and "已寄 1" in j["detail"], j
    other = _POSTERS[kind](client, data, rid="R2").json()      # 別的識別碼撞上：仍說另一批
    assert other["code"] == "in_progress" and "另一批" in other["detail"], other


# ── F3：進行中（未停滯）的 sending 列＝「寄送中」，不算未寄也不算不確定 ──
def _quad(v):
    """(已寄, 未寄, 不確定, 寄送中)，口徑同訊息。"""
    p = v.get("partial", 0)
    return (v["sent"] + v.get("fallback", 0) + p, v["pending"] + v["failed"] - p, v["uncertain"], v.get("in_flight", 0))


def _views(client, run_id, rid, kind):
    lst = client.get("/api/mail-runs", params={"kind": kind}).json()["items"]
    return [_quad(client.get("/api/mail-runs/%d" % run_id).json()),
            _quad(client.get("/api/mail-runs/by-request/" + rid).json()),
            _quad(next(x for x in lst if x["run_id"] == run_id))]


@pytest.mark.parametrize("n", [1, 2])
@pytest.mark.parametrize("kind", ["reminders", "weekly"])
def test_f3_busy_503_sent_count_never_drops(client, data, smtp, lock, kind, n):
    """寄後結果寫不進去（忙碌）：503 說已寄 n，之後查詢、409、停滯、對帳都要是已寄 n。"""
    post = _POSTERS[kind]
    _lock_on_send(smtp, lock, n)
    r = post(client, data, rid="R1")
    lock.release()
    assert r.status_code == 503, r.text
    c = r.json()["counts"]
    want = (c["sent"], c["pending"] + c["failed"], 0, 0)
    assert want[0] == n
    run_id = r.json()["run_id"]
    assert _views(client, run_id, "R1", kind) == [want] * 3
    again = post(client, data, rid="R1", expected=None)
    assert again.status_code == 409 and _quad(again.json()["counts"]) == want, again.text
    detail = client.get("/api/mail-runs/%d" % run_id).json()["details"]
    assert [d["status"] for d in detail][:n] == ["ok"] * n
    _age(data, run_id)
    assert _views(client, run_id, "R1", kind) == [want] * 3
    automail._reconcile(data, automail.get_settings(data), dt.datetime.now())
    assert _views(client, run_id, "R1", kind) == [want] * 3
    assert _states(data, run_id)[:n] == ["ok"] * n and smtp.calls == n
    r = post(client, data, rid="R1", expected=None)
    assert r.status_code == 200 and r.json()["replayed"] is True and smtp.calls == n, r.text


@pytest.mark.parametrize("kind", ["reminders", "weekly"])
def test_f3_sending_row_shown_as_in_flight_until_stale(client, data, smtp, kind):
    """寄到第 2 封程序中斷（結果沒人知道）：停滯前寄送中 1；停滯後不確定 1；對帳後不變。"""
    post = _POSTERS[kind]
    run = _kill_at(data, smtp, 2, kind=kind, rid="R1")
    total = len(_states(data, run.id))
    fresh = (1, total - 2, 0, 1)
    assert _views(client, run.id, "R1", kind) == [fresh] * 3
    r = post(client, data, rid="R1", expected=None)
    assert r.status_code == 409 and _quad(r.json()["counts"]) == fresh, r.text
    assert "寄送中 1" in r.json()["detail"]
    _age(data, run.id)
    stale = (1, total - 2, 1, 0)
    assert _views(client, run.id, "R1", kind) == [stale] * 3
    automail._reconcile(data, automail.get_settings(data), dt.datetime.now())
    assert _views(client, run.id, "R1", kind) == [stale] * 3
    assert smtp.calls == 2
