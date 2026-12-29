"""P17-3：信已寄出／資料已存之後的紀錄寫入失敗，不得被當成主動作失敗；例外字串不得帶出個資。
SMTP 一律假物件。佔鎖的案例每次寫入會真的等滿 busy_timeout。"""
from __future__ import annotations

import datetime as dt
import logging
import sqlite3

import pytest
from sqlalchemy import text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

import test_auto_mail
import test_casebackup
import test_v2111_ad_import
from test_busy import _hold_lock, _release, _smtp
from webvuln import adimport, appsettings, automail, casebackup, cases, main, mailer, security
from webvuln.models import MailLog

NOW = test_auto_mail.MON.replace(hour=9)
LATER = NOW + dt.timedelta(minutes=31)     # 超過「寄送中」30 分鐘
WEEK = automail.iso_week(NOW.date())


def _prep(session):
    test_auto_mail._load(session)
    test_auto_mail._settings(session, time="08:00")   # 不早於啟用時間，才不會另外觸發「上週漏寄」


def _db(engine):
    return Session(engine, expire_on_commit=False)


def _alerts(engine):
    with _db(engine) as s:
        return [ev["subject"] for _k, ev in automail.list_alerts(s)]


def _claim(engine):
    with _db(engine) as s:
        return automail._claim_parts(automail._claim_raw(s, WEEK))[0]


def _pending_files(tmp_path):
    return list(tmp_path.glob("t.db.automail-pending-*"))


def _no_personal_data(caplog):
    txt = caplog.text
    for bad in ("喬峰", "王語嫣", "段譽", "@corp.test", "[parameters:"):
        assert bad not in txt, bad


@pytest.mark.parametrize("release", [False, True])    # 鎖一直沒放／第一次寫失敗後就放開
def test_scheduled_round_sent_then_busy(engine, session, tmp_path, monkeypatch, caplog, release):
    _prep(session)
    holders = []
    sent = _smtp(monkeypatch, on_send=lambda: holders.append(_hold_lock(engine)))
    real = automail._set_claim

    def _claim_then_release(*a, **k):
        try:
            return real(*a, **k)
        except OperationalError:
            while release and holders:
                _release(holders.pop())
            raise

    monkeypatch.setattr(automail, "_set_claim", _claim_then_release)
    try:
        with _db(engine) as db:
            assert automail.tick(db, NOW)["action"] == "send"
        assert len(sent) == 3 and _alerts(engine) == []
        with _db(engine) as db:
            assert automail.claim_status(db, WEEK) == "sent"
            assert automail.week_unsent(db, automail.get_settings(db), NOW + dt.timedelta(days=1)) is None
        if not release:
            assert _pending_files(tmp_path)          # 寫在檔案裡，服務重啟也還在
            with _db(engine) as db:                  # 鎖還沒放：31 分後不得標中斷、不得告警
                assert automail.tick(db, LATER)["action"] == "idle"
            assert _claim(engine) == "running" and _alerts(engine) == []
    finally:
        while holders:
            _release(holders.pop())
    with _db(engine) as db:
        automail.tick(db, LATER)
    assert _claim(engine) == "sent" and len(sent) == 3 and _alerts(engine) == []
    with _db(engine) as db:
        st = automail.get_state(db)
        assert st["last_run"]["sent"] == 3 and len(st["history"]) == 1 and st["missed"] == []
        assert appsettings.get_json(db, automail.LAST_SENT_KEY, None)
    assert not _pending_files(tmp_path)
    _no_personal_data(caplog)


def test_run_now_record_pending_no_false_alarm(client, engine, session, monkeypatch, caplog):
    test_auto_mail._load(session, dt.date.today())
    test_auto_mail._settings(session)
    holders = []
    sent = _smtp(monkeypatch, on_send=lambda: holders.append(_hold_lock(engine)))
    try:
        r = client.post("/api/auto-mail/run-now", json={"confirm": True})
    finally:
        while holders:
            _release(holders.pop())
    assert r.status_code == 200 and r.json()["record_pending"] is True, r.text
    again = client.post("/api/auto-mail/run-now", json={"confirm": True})
    assert again.status_code == 409 and "sent" in again.json()["detail"], again.text
    later = dt.datetime.now() + dt.timedelta(minutes=31)
    with _db(engine) as db:
        automail.tick(db, later)
        week = automail.iso_week(dt.date.today())
        assert automail.claim_status(db, week) == "sent"
    # 啟用時間是很久以前，所以 tick 會照常補記「上週漏寄」；這裡只看本週不得有任何告警
    assert len([m for m in sent if "admin" not in str(m)]) == 3
    assert [a for a in _alerts(engine) if week in a] == []
    _no_personal_data(caplog)


def test_run_now_normal_is_not_pending(client, session, monkeypatch):
    test_auto_mail._load(session, dt.date.today())
    test_auto_mail._settings(session)
    _smtp(monkeypatch)
    r = client.post("/api/auto-mail/run-now", json={"confirm": True})
    assert r.status_code == 200 and r.json()["record_pending"] is False, r.text


def test_alert_created_later_when_busy_and_log_has_no_personal_data(engine, session, monkeypatch, caplog):
    """第一封寄出後別人佔鎖、第二封被拒 → 該告警但寫不進去：下次 tick 補建；log 不含姓名／信箱。"""
    _prep(session)
    holders, n = [], []

    class _Fake:
        def __init__(self, *a, **k):
            pass

        def starttls(self):
            pass

        def sendmail(self, frm, to, msg):
            n.append(1)
            if len(n) == 1:
                holders.append(_hold_lock(engine))
            else:
                raise RuntimeError("rejected")

        def quit(self):
            pass

    monkeypatch.setattr(mailer.smtplib, "SMTP", _Fake)
    try:
        with _db(engine) as db:
            automail.tick(db, NOW)
    finally:
        while holders:
            _release(holders.pop())
    assert _alerts(engine) == []
    with _db(engine) as db:
        automail.tick(db, NOW + dt.timedelta(minutes=1))
    assert len(_alerts(engine)) == 1 and "沒寄到" in _alerts(engine)[0]
    _no_personal_data(caplog)


def test_alert_mail_not_resent_when_result_write_is_busy(engine, session, monkeypatch):
    _prep(session)
    automail.save_settings(session, {"alert_recipients": "admin@corp.test"})
    assert automail.try_claim(session, WEEK, "sent")          # 本週已寄，tick 只處理告警
    holders = []
    sent = _smtp(monkeypatch, on_send=lambda: holders.append(_hold_lock(engine)))
    try:
        with _db(engine) as db:
            automail.raise_alert(db, automail.get_settings(db), WEEK, "k", "主旨", "內文", NOW)
    finally:
        while holders:
            _release(holders.pop())
    with _db(engine) as db:
        automail.tick(db, LATER)
    with _db(engine) as db:
        ev = automail.list_alerts(db)[0][1]
    assert len(sent) == 1 and ev["status"] == "ok", ev


def _db_error():
    return OperationalError("INSERT INTO app_user VALUES (?, ?)", ("喬峰", "qiaofeng@corp.test"),
                            sqlite3.OperationalError("disk I/O error"))


def test_run_failure_stores_safe_summary_only(engine, session, monkeypatch, caplog):
    _prep(session)

    def _boom(*a, **k):
        raise _db_error()

    monkeypatch.setattr(automail, "build_jobs", _boom)
    with _db(engine) as db:
        res = automail.tick(db, NOW)["result"]
    assert res["error"] == "OperationalError: disk I/O error"
    with _db(engine) as db:
        body = automail.list_alerts(db)[0][1]["body"]
        assert "disk I/O error" in body and "喬峰" not in body and "@corp.test" not in body
    _no_personal_data(caplog)


def test_engine_errors_never_carry_parameters(engine):
    holder = _hold_lock(engine)
    try:
        with pytest.raises(OperationalError) as e, engine.begin() as c:
            c.execute(text("INSERT INTO audit_log (username) VALUES (:u)"), {"u": "喬峰"})
    finally:
        _release(holder)
    assert "喬峰" not in str(e.value) and "喬峰" not in repr(e.value)


@pytest.mark.parametrize("target,want", [("owner:王小明", "owner:***"), ("user:mail:王小明", "user:***"),
                                         ("mail:王小明", "mail:***"), ("batch:12", "batch:12")])
def test_audit_log_masks_target(session, monkeypatch, caplog, target, want):
    def _busy(db, **kw):
        raise OperationalError("x", {}, sqlite3.OperationalError("database is locked"))

    monkeypatch.setattr(security, "log_audit", _busy)
    assert main._audit_after_commit(session, username="u1", action="a", target=target) is True
    assert "target=%s" % want in caplog.text and "username=u1" in caplog.text and "王小明" not in caplog.text


def _busy_set_json(monkeypatch, key):
    real = appsettings.set_json

    def _f(db, k, v):
        if k == key:
            raise OperationalError("x", {}, sqlite3.OperationalError("database is locked"))
        return real(db, k, v)

    monkeypatch.setattr(appsettings, "set_json", _f)


def test_ad_import_history_busy_still_succeeds(client, session, monkeypatch):
    t = test_v2111_ad_import
    t._load(session)
    pv = t._post(client, t._base_rows()).json()
    _busy_set_json(monkeypatch, adimport.HIST_KEY)
    r = t._post(client, t._base_rows(), apply=True, token=pv["token"])
    assert r.status_code == 200 and r.json()["record_pending"] is True, r.text


def test_confirm_pick_history_busy_still_succeeds(client, session, monkeypatch):
    t = test_v2111_ad_import
    t._load(session)
    pv = t._post(client, t._base_rows()).json()
    bid = t._post(client, t._base_rows(), apply=True, token=pv["token"]).json()["batch_id"]
    _busy_set_json(monkeypatch, adimport.HIST_KEY)
    r = client.post("/api/users/ad-import/confirm", json={"name": "王小明", "employee_id": "1005", "batch_id": bid})
    assert r.status_code == 200 and r.json()["record_pending"] is True, r.text
    assert t._users(session)["王小明"].employee_id == "1005"


def test_case_restore_overrides_busy_still_succeeds(client, engine, tmp_path, monkeypatch):
    s = test_casebackup._db(tmp_path, "t.db")        # 跟 client 同一個 DB
    c = test_casebackup._case(s, "A")
    c.status = "處理中"
    s.commit()
    data = casebackup.export(s)
    c.status = ""
    s.commit()
    s.close()

    def _busy(*a, **k):
        raise OperationalError("x", {}, sqlite3.OperationalError("database is locked"))

    monkeypatch.setattr(cases, "apply_owner_overrides", _busy)
    r = client.post("/api/cases/restore", json={"data": data, "apply": True, "overwrite": True})
    assert r.status_code == 200 and r.json()["applied"] and r.json()["record_pending"] is True, r.text


def test_maillog_lost_is_flagged(client, engine, session, monkeypatch):
    test_auto_mail._load(session, dt.date.today())
    test_auto_mail._settings(session)
    holders = []
    _smtp(monkeypatch, on_send=lambda: holders.append(_hold_lock(engine)))
    try:
        r = client.post("/api/send-reminders", json={"owners": ["喬峰"]})
    finally:
        while holders:
            _release(holders.pop())
    assert r.status_code == 200 and r.json()["record_pending"] is True, r.text
    assert session.query(MailLog).count() == 0
