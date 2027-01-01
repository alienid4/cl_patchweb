"""P17：資料庫忙碌（寫入鎖被別人佔超過 busy_timeout）時，回友善的 503，不回 500。
每個案例會真的等滿 busy_timeout（約 5 秒）。"""
from __future__ import annotations

import datetime as dt
import logging
import sqlite3

import pytest
from sqlalchemy import text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

import test_auto_mail
import test_mailer
from webvuln import appsettings, automail, mailer, security
from webvuln.models import AuditLog, ImportBatch, User

BUSY = "系統忙碌，請稍候再試"
ROWS = [{"host": "h1", "plugin_id": "p1", "sheet_key": "s"}]


def _hold_lock(engine):
    holder = engine.raw_connection()
    holder.cursor().execute("BEGIN IMMEDIATE")
    return holder


def _release(holder):
    holder.rollback()
    holder.close()


@pytest.mark.parametrize("password", ["pw12345", "wrong"])     # 成功要寫 session、失敗要寫操作紀錄
def test_login_busy_answers_503(client, engine, password):
    with Session(engine) as s:
        security.create_user(s, "u1", "pw12345", role="super_admin")
    holder = _hold_lock(engine)
    try:
        r = client.post("/api/login", json={"username": "u1", "password": password})
    finally:
        _release(holder)
    assert r.status_code == 503 and r.json() == {"detail": BUSY}, r.text
    assert "set-cookie" not in r.headers


def test_other_write_endpoint_busy_answers_503_without_personal_data(client, engine, caplog):
    holder = _hold_lock(engine)
    try:
        with caplog.at_level(logging.WARNING, logger="webvuln.main"):
            r = client.post("/api/email-settings", json={"smtp_host": "mail.example.test"})
    finally:
        _release(holder)
    assert r.status_code == 503 and r.json() == {"detail": BUSY}, r.text
    logged = [rec.getMessage() for rec in caplog.records if rec.name == "webvuln.main"]
    assert any("/api/email-settings" in m and "database is locked" in m for m in logged), logged
    assert not any("mail.example.test" in m for m in logged)     # 不把 SQL 參數寫進 log


def test_other_operational_error_is_not_masked(client, engine):
    with engine.begin() as c:
        c.execute(text("DROP TABLE audit_log"))
    with pytest.raises(OperationalError, match="no such table"):     # 維持原行為（正式環境＝500）
        client.post("/api/email-settings", json={"smtp_host": "mail.example.test"})


@pytest.mark.parametrize("what", ["import", "delete"])
def test_audit_busy_after_commit_still_succeeds(client, engine, monkeypatch, caplog, what):
    """主資料已寫入、寫操作紀錄才遇忙：照回成功（回 503 會讓人重做而重複匯入），標 audit_pending。"""
    for _ in range(2 if what == "delete" else 0):
        assert client.post("/api/import", json={"findings": ROWS}).status_code == 200
    holders, real = [], security.log_audit

    def _busy_audit(db, **kw):
        holders.append(_hold_lock(engine))
        return real(db, **kw)

    with Session(engine) as s:
        before = s.query(ImportBatch).count()
        audits = s.query(AuditLog).count()
        latest = max((b.id for b in s.query(ImportBatch)), default=0)
    monkeypatch.setattr(security, "log_audit", _busy_audit)
    try:
        with caplog.at_level(logging.ERROR, logger="webvuln.main"):
            r = (client.post("/api/import", json={"findings": ROWS}) if what == "import"
                 else client.delete("/api/batches/%d" % latest))
    finally:
        for h in holders:
            _release(h)
    assert r.status_code == 200, r.text
    assert r.json()["audit_pending"] is True
    with Session(engine) as s:
        assert s.query(ImportBatch).count() == before + (1 if what == "import" else -1)
        assert s.query(AuditLog).count() == audits
    action = "import" if what == "import" else "delete_batch"
    assert any("操作紀錄未寫入" in rec.getMessage() and action in rec.getMessage() for rec in caplog.records)


def test_import_normally_has_no_audit_pending(client):
    r = client.post("/api/import", json={"findings": ROWS})
    assert r.status_code == 200 and r.json()["audit_pending"] is False, r.text


# ── P17-2：信已寄出／資料已存，才遇忙 → 照回成功（回 503「請稍候再試」會讓人重按而重複寄信）──
def _smtp(monkeypatch, on_send=None):
    sent = []

    class _Fake:
        def __init__(self, host, port, timeout=0):
            pass

        def starttls(self):
            pass

        def sendmail(self, frm, to, msg):
            sent.append(list(to))
            if on_send and len(sent) == 1:
                on_send()

        def noop(self):
            return (250, b"OK")

        def quit(self):
            pass

    monkeypatch.setattr(mailer.smtplib, "SMTP", _Fake)     # 絕不真的連 SMTP（automail 用同一個 smtplib）
    return sent


def _busy_at_audit(monkeypatch, engine):
    holders, real = [], security.log_audit

    def _audit(db, **kw):
        if not holders:
            holders.append(_hold_lock(engine))
        return real(db, **kw)

    monkeypatch.setattr(security, "log_audit", _audit)
    return holders


def _prepare_mail(session, what):
    if what in ("send-reminders", "send-weekly"):
        test_mailer._load(session)
        test_mailer._users(session)
        boss = session.query(User).filter(User.username == "01000002").one()
        boss.weekly_report = True
        session.commit()
        appsettings.set_email_config(session, test_mailer.CFG)
    else:
        test_auto_mail._load(session, dt.date.today())
        test_auto_mail._settings(session)


MAIL_CALLS = {   # 端點：(參數, 應寄出幾封)
    "send-reminders": ({"json": {"owners": ["喬峰"], "request_id": "busy", "expected_last_run_id": None}}, 1),
    "send-weekly": ({"json": {"request_id": "busy", "expected_last_run_id": None}}, 1),
    "auto-mail/test": ({"json": {"to": "me@corp.test", "department": test_auto_mail.DEPT}}, 2),
}


def _logged_missing_audit(caplog, action, username="(未登入)"):
    return any("操作紀錄未寫入" in m and "action=%s " % action in m and "username=%s " % username in m
               for m in (r.getMessage() for r in caplog.records))


@pytest.mark.parametrize("what", ["send-reminders", "send-weekly", "auto-mail/test"])
def test_mail_sent_then_audit_busy_still_succeeds(client, engine, session, monkeypatch, caplog, what):
    _prepare_mail(session, what)
    sent = _smtp(monkeypatch)
    holders = _busy_at_audit(monkeypatch, engine)
    kwargs, mails = MAIL_CALLS[what]
    try:
        r = client.post("/api/" + what, **kwargs)
    finally:
        for h in holders:
            _release(h)
    assert r.status_code == 200 and r.json()["record_pending"] is True, r.text
    assert holders and len(sent) == mails
    action = what.replace("auto-mail/", "auto_mail_").replace("-", "_")
    assert _logged_missing_audit(caplog, action), caplog.text


@pytest.mark.parametrize("what", ["send-reminders", "send-weekly"])   # run-now／test-run 在 test_p18_c_auto_mail.py
def test_busy_from_the_moment_first_mail_goes_out(client, engine, session, monkeypatch, caplog, what):
    """寄第一封時別人就拿走寫入鎖：寄信紀錄、操作紀錄全寫不進去，要回 503「不要直接重寄」、每封只寄一次。"""
    _prepare_mail(session, what)
    holders = []
    sent = _smtp(monkeypatch, on_send=lambda: holders.append(_hold_lock(engine)))
    kwargs, mails = MAIL_CALLS[what]
    try:
        r = client.post("/api/" + what, **kwargs)
    finally:
        for h in holders:
            _release(h)
    assert r.status_code == 503 and r.json()["code"] == "busy_after_send", r.text
    assert r.json()["detail"].startswith(MAIL_BUSY)
    assert holders and len(sent) == mails
    action = what.replace("auto-mail/", "auto_mail_").replace("-", "_")
    assert _logged_missing_audit(caplog, action), caplog.text


@pytest.mark.parametrize("what", ["create", "delete"])
def test_account_saved_then_audit_busy_still_succeeds(client, engine, session, monkeypatch, caplog, what):
    if what == "delete":
        uid = security.create_user(session, "gone", "pw12345").id
    holders = _busy_at_audit(monkeypatch, engine)
    try:
        r = (client.post("/api/users/local", json={"username": "new1", "password": "pw12345"}) if what == "create"
             else client.delete("/api/users/%d" % uid))
    finally:
        for h in holders:
            _release(h)
    assert r.status_code == 200 and holders, r.text
    with Session(engine) as s:
        assert [u.username for u in s.query(User)] == (["new1"] if what == "create" else [])
    assert _logged_missing_audit(caplog, "local_user" if what == "create" else "delete_user"), caplog.text


# ── P17-5：寄信端點遇忙 → 不能叫人「稍候再試」（信可能已寄出，重按會重複寄）──
MAIL_BUSY = "系統忙碌：信件可能已經寄出，請先到寄送紀錄確認，不要直接重寄"
MAIL_ENDPOINTS = [   # (端點, 參數, 寄信函式所在模組, 函式名)
    ("email-test", {"json": {}}, mailer, "send_test"),
    ("send-reminders", {"json": {"owners": ["喬峰"], "request_id": "busy", "expected_last_run_id": None}}, mailer, "send_plan"),
    ("send-weekly", {"json": {"request_id": "busy", "expected_last_run_id": None}}, mailer, "send_weekly"),
    ("auto-mail/test", {"json": {"to": "me@corp.test", "department": test_auto_mail.DEPT}}, automail, "sample_test"),
    ("auto-mail/test-run", {"json": {"to": "me@corp.test"}}, automail, "test_run"),
    ("auto-mail/run-now", {"json": {"confirm": True, "request_id": "busy", "expected_last_run_id": None}},
     automail, "run_now"),
]


@pytest.mark.parametrize("path,kwargs,module,func", MAIL_ENDPOINTS, ids=[c[0] for c in MAIL_ENDPOINTS])
def test_mail_endpoint_busy_warns_not_to_resend(client, session, monkeypatch, path, kwargs, module, func):
    _prepare_mail(session, "send-weekly" if path.startswith("send-") else "auto-mail/test")
    _smtp(monkeypatch)

    def _locked(*a, **kw):
        raise OperationalError("UPDATE x", {}, sqlite3.OperationalError("database is locked"))

    monkeypatch.setattr(module, func, _locked)
    r = client.post("/api/" + path, **kwargs)
    # 六支寄信端點都接上寄送旗標（P18）：還沒開始寄就遇忙＝確定沒寄出
    assert r.status_code == 503 and r.json()["code"] == "busy_before_send", r.text
    assert "沒有寄出任何信件" in r.json()["detail"]


@pytest.mark.parametrize("path,kwargs,module,func", MAIL_ENDPOINTS, ids=[c[0] for c in MAIL_ENDPOINTS])
def test_mail_endpoint_busy_after_send_started_warns_not_to_resend(client, session, monkeypatch, path, kwargs,
                                                                   module, func):
    _prepare_mail(session, "auto-mail/test")
    _smtp(monkeypatch)

    def _locked(*a, **kw):
        kw["hooks"].on_send_start()
        raise OperationalError("UPDATE x", {}, sqlite3.OperationalError("database is locked"))

    monkeypatch.setattr(module, func, _locked)
    r = client.post("/api/" + path, **kwargs)
    assert r.status_code == 503 and r.json()["code"] == "busy_after_send", r.text
    assert r.json()["detail"].startswith(MAIL_BUSY)


def test_run_now_busy_after_mail_sent_warns_not_to_resend(client, engine, session, monkeypatch):
    """真的佔鎖：寄第一封時別人拿走寫入鎖、一直不放。"""
    _prepare_mail(session, "auto-mail/run-now")
    holders = []
    sent = _smtp(monkeypatch, on_send=lambda: holders.append(_hold_lock(engine)))
    try:
        r = client.post("/api/auto-mail/run-now",
                        json={"confirm": True, "request_id": "busy", "expected_last_run_id": None})
    finally:
        for h in holders:
            _release(h)
    assert len(sent) == 1 and r.status_code == 503 and r.json()["code"] == "busy_after_send", r.text
    assert r.json()["detail"].startswith(MAIL_BUSY)
