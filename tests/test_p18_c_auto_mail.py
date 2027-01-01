"""P18 工作單 C：自動寄信接上寄信輪次狀態機（設計 2.2～2.5、2.8、2.11～2.13、2.15）。

測試名開頭 nXX＝設計第 6 節驗收編號。全程假 SMTP，絕不真的寄信；遇忙用第二條連線持 BEGIN IMMEDIATE。"""
from __future__ import annotations

import datetime as dt
import email
import smtplib
import sqlite3
import threading
import types
import uuid
from email.header import decode_header, make_header

import pytest
from sqlalchemy import event, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, sessionmaker

import test_auto_mail
from webvuln import appsettings, automail, mailrun, security
from webvuln import main as webmain
from webvuln.db import _make_engine
from webvuln.models import AuditLog, MailLog, MailRun

MON = dt.datetime(2026, 10, 26, 8, 0)     # 2026-W44 週一
WEEK, NEXT_WEEK = "2026-W44", "2026-W45"
ALERT_TO = "ops@corp.test"


class Killed(BaseException):
    """模擬程序在寄送中被砍：send_run 不接 BaseException，輪停在 sending。"""


class FakeSMTP:
    def __init__(self):
        self.sent, self.alerts, self.calls = [], [], 0
        self.script, self.noop_hook, self.connect_error = {}, None, None

    def factory(self, host="", port=0, timeout=0):
        outer = self
        if outer.connect_error:
            raise outer.connect_error

        class _Conn:
            def starttls(self):
                pass

            def noop(self):
                if outer.noop_hook:
                    outer.noop_hook(outer.calls)
                return (250, b"OK")

            def sendmail(self, frm, to, msg):
                m = email.message_from_string(msg)
                subject = str(make_header(decode_header(m["Subject"])))
                if "告警" in subject:
                    outer.alerts.append({"to": list(to), "subject": subject,
                                         "body": m.get_payload(decode=True).decode("utf-8")})
                    return {}
                outer.calls += 1
                act = outer.script.get(outer.calls)
                if isinstance(act, BaseException):
                    raise act
                if callable(act):
                    act = act()
                outer.sent.append({"to": list(to), "subject": subject})
                return act or {}

            def quit(self):
                pass

            def close(self):
                pass

        return _Conn()


@pytest.fixture
def smtp(monkeypatch):
    fake = FakeSMTP()
    monkeypatch.setattr(smtplib, "SMTP", fake.factory)
    return fake


@pytest.fixture
def fast_busy(engine):
    @event.listens_for(engine, "connect")
    def _short(conn, _rec):
        cur = conn.cursor()
        cur.execute("PRAGMA busy_timeout=50")
        cur.close()
    engine.dispose()


class Lock:
    def __init__(self, engine):
        self.engine, self.conn = engine, None

    def hold(self):
        if self.conn is None:
            self.conn = self.engine.raw_connection()
            self.conn.cursor().execute("BEGIN IMMEDIATE")

    def release(self):
        if self.conn is not None:
            self.conn.rollback()
            self.conn.close()
            self.conn = None


@pytest.fixture
def lock(engine, fast_busy):
    lk = Lock(engine)
    yield lk
    lk.release()


@pytest.fixture
def factory(engine):
    return sessionmaker(bind=engine, expire_on_commit=False, class_=Session)


def _prep(session, base=MON.date(), **kw):
    test_auto_mail._load(session, base)
    kw.setdefault("alert_recipients", ALERT_TO)
    test_auto_mail._settings(session, **kw)


def _api_prep(session, **kw):
    _prep(session, dt.date.today(), **kw)


def _runs(db, **where):
    db.rollback()
    q = select(MailRun.__table__).order_by(MailRun.id)
    for k, v in where.items():
        q = q.where(getattr(MailRun, k) == v)
    return db.execute(q).all()


def _states(db, run_id):
    db.rollback()
    return [s for (s,) in db.execute(select(MailLog.status).where(MailLog.run_id == run_id).order_by(MailLog.id))]


def _claim(db, week=WEEK):
    db.rollback()
    return automail.claim_status(db, week)


def _last_sent(db):
    db.rollback()
    return appsettings.get_json(db, automail.LAST_SENT_KEY, None)


def _alerts(db):
    db.rollback()
    return [ev for _k, ev in automail.list_alerts(db)]


def _body(**kw):
    out = {"confirm": True, "request_id": uuid.uuid4().hex, "expected_last_run_id": None}
    out.update(kw)
    return out


def _run_now_api(client, **kw):
    return client.post("/api/auto-mail/run-now", json=_body(**kw))


def _refused(db, now, **kw):
    with pytest.raises(automail.RunRefused) as e:
        automail.run_now(db, now, "admin", **kw)
    return e.value.body


def _killed_round(session, smtp, at=2, now=MON):
    """排程寄到第 at 封時程序被砍，回那一輪的 id。"""
    smtp.script[at] = Killed()
    with pytest.raises(Killed):
        automail.tick(session, now)
    smtp.script.clear()
    return _runs(session)[-1].id


def _busy_error():
    return OperationalError("UPDATE x", {}, sqlite3.OperationalError("database is locked"))


def _raise_busy(*a, **kw):
    raise _busy_error()


# ── 1. 組信或開輪遇忙 ──
def test_n01_open_busy_sends_nothing_and_next_tick_sends(session, smtp, lock):
    _prep(session)
    lock.hold()
    with pytest.raises(OperationalError):
        automail.tick(session, MON)
    lock.release()
    assert smtp.calls == 0 and _runs(session) == [] and _claim(session) is None
    assert automail.tick(session, MON.replace(minute=1))["result"]["sent"] == 3


def test_n01_build_busy_keeps_claim_untouched(session, smtp, monkeypatch):
    _prep(session)
    with monkeypatch.context() as m:
        m.setattr(automail, "build_jobs", _raise_busy)
        with pytest.raises(OperationalError):
            automail.tick(session, MON)
    assert smtp.calls == 0 and _runs(session) == [] and _claim(session) is None and _alerts(session) == []
    assert automail.tick(session, MON.replace(minute=1))["result"]["sent"] == 3


# ── 2. 第一封寄前遇忙 ──
def test_n02_busy_before_first_mail_marks_error_one_alert_no_retry(session, smtp, lock, monkeypatch):
    _prep(session)
    smtp.noop_hook = lambda n: lock.hold()
    real = mailrun.finish_run

    def _finish(*a, **kw):
        lock.release()
        return real(*a, **kw)

    monkeypatch.setattr(mailrun, "finish_run", _finish)
    r = automail.tick(session, MON)
    smtp.noop_hook = None
    assert smtp.calls == 0 and r["result"]["pending"] == 3 and r["result"]["run_status"] == "aborted"
    assert _claim(session) == "error"
    assert len(smtp.alerts) == 1 and "沒有寄出" in smtp.alerts[0]["body"]
    for m in (5, 15, 25):
        assert automail.tick(session, MON.replace(minute=m))["action"] == "idle"
    assert smtp.calls == 0 and len(smtp.alerts) == 1


# ── 8. 寄後的附屬寫入各自遇忙 ──
@pytest.mark.parametrize("target", ["push_state", "log_audit", "raise_alert"])
def test_n08_side_writes_busy_do_not_change_result(session, smtp, monkeypatch, target):
    _prep(session)
    smtp.script[2] = smtplib.SMTPRecipientsRefused({"x": (550, b"no")})   # 有失敗列 → 會走告警
    owner, name = {"push_state": (automail, "_push_state"), "log_audit": (security, "log_audit"),
                   "raise_alert": (automail, "raise_alert")}[target]
    monkeypatch.setattr(owner, name, _raise_busy)
    r = automail.tick(session, MON)
    assert r["action"] == "send" and (r["result"]["sent"], r["result"]["failed"]) == (2, 1)
    assert _claim(session) == "sent" and _last_sent(session)
    assert [x.status for x in _runs(session)] == ["done"]


# ── 9. 併發雙寄 ──
@pytest.mark.parametrize("force", [False, True])
def test_n09_run_now_while_tick_is_sending_is_refused(session, smtp, factory, force):
    _prep(session)
    got = []

    def _again():
        with factory() as other:
            got.append(_refused(other, MON, force=force))

    smtp.script[1] = _again
    r = automail.tick(session, MON)
    assert r["result"]["sent"] == 3 and smtp.calls == 3
    assert got[0]["code"] == "in_progress" and got[0]["can_force"] is False
    assert got[0]["counts"]["pending"] == 2 and got[0]["counts"]["in_flight"] == 1
    assert "未寄 2" in got[0]["detail"] and "寄送中 1" in got[0]["detail"]


def _race(monkeypatch, makers, **kw):
    """兩條執行緒都組完信才一起開輪。"""
    real, barrier = automail.build_jobs, threading.Barrier(len(makers))

    def _build(*a, **k):
        jobs = real(*a, **k)
        barrier.wait(30)
        return jobs

    monkeypatch.setattr(automail, "build_jobs", _build)
    out = []

    def _go(maker):
        with maker() as db:
            try:
                out.append(automail.run_now(db, MON.replace(hour=9), "admin", **kw))
            except automail.RunRefused as e:
                out.append(e.body)

    threads = [threading.Thread(target=_go, args=(m,)) for m in makers]
    for t in threads:
        t.start()
    for t in threads:
        t.join(60)
    return out


def test_n09_two_threads_force_at_once_only_one_sends(session, smtp, factory, monkeypatch):
    _prep(session)
    last = automail.tick(session, MON)["result"]["run_id"]
    session.rollback()
    out = _race(monkeypatch, [factory, factory], force=True, expected_last_run_id=last)
    assert smtp.calls == 6 and len(_runs(session)) == 2
    assert sorted(o.get("code", "ok") for o in out) in (["ok", "stale_view"], ["in_progress", "ok"])


def test_n09_two_engines_as_two_processes(session, smtp, engine, factory, monkeypatch):
    _prep(session)
    other = _make_engine(str(engine.url))
    try:
        second = sessionmaker(bind=other, expire_on_commit=False, class_=Session)
        out = _race(monkeypatch, [factory, second], expected_last_run_id=None)
    finally:
        other.dispose()
    assert smtp.calls == 3 and len(_runs(session)) == 1
    assert sum(1 for o in out if "code" in o) == 1


# ── 11. 停滯改看心跳 ──
def test_n11_long_send_with_progress_is_not_reported_stalled(session, smtp, factory, monkeypatch):
    _prep(session, catchup_until="08:00")
    now = {"t": MON}
    monkeypatch.setattr(automail, "_clock", lambda start: (lambda: now["t"]))
    seen = []

    def _slow():
        now["t"] += dt.timedelta(minutes=25)

    def _check():
        with factory() as other:
            t = now["t"] + dt.timedelta(minutes=5)     # 認領已超過 30 分、心跳 5 分前
            cfg = automail.get_settings(other)
            seen.append((automail.week_unsent(other, cfg, t), automail.alert_banner(other, t),
                         automail.health_status(other, t)["overdue_unsent"], automail.tick(other, t)["action"]))

    smtp.script = {1: _slow, 2: _slow, 3: _check}
    r = automail.tick(session, MON)
    assert seen == [(None, [], False, "idle")]
    assert r["result"]["sent"] == 3 and _claim(session) == "sent"


# ── 12. 重啟中斷 ──
def test_n12_killed_midrun_blocks_then_interrupted_and_never_resends(session, smtp):
    _prep(session)
    run_id = _killed_round(session, smtp)
    assert _claim(session) == "running"
    assert automail.tick(session, MON.replace(minute=20))["action"] == "idle"
    assert _refused(session, MON.replace(minute=20), force=True)["code"] == "in_progress"
    assert automail.tick(session, MON.replace(minute=31))["action"] == "interrupted"
    assert _claim(session) == "interrupted" and _states(session, run_id) == ["ok", "sending", "pending"]
    for t in (MON.replace(minute=40), MON.replace(hour=13), MON + dt.timedelta(days=2)):
        assert automail.tick(session, t)["action"] == "idle"
    assert smtp.calls == 2 and len(smtp.sent) == 1
    assert len(automail.get_state(session)["missed"]) == 1
    assert session.query(AuditLog).filter_by(action="auto_mail_interrupted").count() == 1
    assert [a["key"] for a in _alerts(session)] == ["run:%d" % run_id]
    assert "已寄出 1 封、未寄 1 封、不確定 1 封（共 3）" in smtp.alerts[0]["body"]
    assert "沒有寄出" not in smtp.alerts[0]["body"]
    texts = [x["text"] for x in automail.alert_banner(session, MON.replace(hour=13))]
    assert any("已寄出 1、未寄 1、不確定 1" in t for t in texts)


# ── 15. 舊版 running 的文案 ──
def test_n15_legacy_running_reads_as_uncertain(session, smtp):
    _prep(session)
    automail.try_claim(session, WEEK, "running", MON)
    before = [x["text"] for x in automail.alert_banner(session, MON.replace(hour=13))]
    assert before and "不確定" in before[0] and "沒有寄出" not in before[0]
    automail.tick(session, MON.replace(hour=13))
    assert len(smtp.alerts) == 1
    a = smtp.alerts[0]
    assert "寄出狀況不確定" in a["body"] and "不要直接重寄" in a["body"]
    assert "沒有寄出" not in a["body"] + a["subject"]
    after = [x["text"] for x in automail.alert_banner(session, MON.replace(hour=13, minute=5))]
    assert after and "不確定" in after[0]


# ── 19. 跨週中斷照樣對帳 ──
def test_n19_last_week_stalled_run_is_reconciled_and_this_week_sends(session, smtp):
    _prep(session)
    old = _killed_round(session, smtp)
    r = automail.tick(session, MON + dt.timedelta(days=7))
    assert r["action"] == "send" and r["result"]["sent"] >= 2
    run = _runs(session, id=old)[0]
    assert run.status == "interrupted" and run.lock_key is None
    assert _claim(session) == "interrupted" and _claim(session, NEXT_WEEK) == "sent"
    assert "run:%d" % old in [a["key"] for a in _alerts(session)]


# ── 20. 上週補寄進行中，本週排程不併發（用直接插入的鎖列模擬）──
def test_n20_held_auto_lock_blocks_this_week(session, smtp):
    _prep(session)
    row = MailRun(kind="auto", week="2026-W43", lock_key="auto", request_id="resume-1", owner_token="t",
                  heartbeat_at=MON, status="sending", created_at=MON, test_mode=False)
    session.add(row)
    session.commit()
    row.root_run_id = row.id
    session.commit()
    assert automail.tick(session, MON.replace(minute=1))["action"] == "idle"
    assert _refused(session, MON.replace(minute=2), force=True)["code"] == "in_progress"
    assert smtp.calls == 0 and _claim(session) is None and len(_runs(session)) == 1
    row.status, row.lock_key = "done", None
    session.commit()
    assert automail.tick(session, MON.replace(minute=3))["result"]["sent"] == 3


# ── 21. 三種 503（自動寄信路徑）──
def test_n21_busy_before_send(client, session, smtp, lock):
    _api_prep(session)
    lock.hold()
    r = _run_now_api(client)
    j = r.json()
    assert r.status_code == 503 and j["code"] == "busy_before_send" and j["run_id"] is None
    assert "沒有寄出任何信件" in j["detail"] and smtp.calls == 0


def test_n21_busy_locked(client, session, smtp, lock):
    _api_prep(session)
    smtp.noop_hook = lambda n: lock.hold()
    r = _run_now_api(client)
    j = r.json()
    assert r.status_code == 503 and j["code"] == "busy_locked", r.text
    assert smtp.calls == 0 and j["run_id"] and j["counts"] == {"sent": 0, "pending": 3, "uncertain": 0, "failed": 0, "in_flight": 0}
    assert "尚未寄出" in j["detail"]


def test_n21_busy_after_send(client, session, smtp, lock):
    _api_prep(session)
    smtp.script[1] = lock.hold
    r = _run_now_api(client)
    j = r.json()
    assert r.status_code == 503 and j["code"] == "busy_after_send", r.text
    assert j["detail"].startswith("系統忙碌：信件可能已經寄出") and "（已寄 1、未寄 2、不確定 0）" in j["detail"]
    assert j["counts"] == {"sent": 1, "pending": 2, "uncertain": 0, "failed": 0, "in_flight": 0} and smtp.calls == 1


@pytest.mark.parametrize("path", ["test", "test-run"])
def test_n21_test_send_endpoints_use_three_codes(client, session, smtp, lock, path):
    _api_prep(session)
    body = {"to": "me@corp.test", "department": test_auto_mail.DEPT}
    lock.hold()
    assert client.post("/api/auto-mail/" + path, json=body).json()["code"] == "busy_before_send"
    lock.release()
    smtp.script[1] = lock.hold
    r = client.post("/api/auto-mail/" + path, json=body)
    assert r.status_code == 503 and r.json()["code"] == "busy_after_send", r.text


def test_n21_db_busy_uses_memory_only_and_resume_is_a_mail_path():
    assert "/api/mail-runs/{id}/resume" in webmain._MAIL_PATHS
    import asyncio
    state = types.SimpleNamespace(run_opened=True, send_started=True, run_id=7,
                                  send_progress={"sent": 2, "pending": 3, "uncertain": 1, "failed": 1})
    req = types.SimpleNamespace(state=state, method="POST",
                                scope={"route": types.SimpleNamespace(path="/api/auto-mail/run-now")})
    res = asyncio.run(webmain._db_busy(req, _busy_error()))    # 沒有任何資料庫可查
    assert res.status_code == 503 and "（已寄 2、未寄 4、不確定 1）" in res.body.decode("utf-8")


def test_n21_unwired_request_keeps_old_message():
    """旗標還沒掛上就遇忙（例如登入檢查時）：寄信路徑仍回保守的舊訊息。"""
    import asyncio
    import json
    req = types.SimpleNamespace(state=types.SimpleNamespace(), method="POST",
                                scope={"route": types.SimpleNamespace(path="/api/send-reminders")})
    res = asyncio.run(webmain._db_busy(req, _busy_error()))
    body = json.loads(res.body)
    assert res.status_code == 503 and set(body) == {"detail"} and "不要直接重寄" in body["detail"]


# ── 21a. 檢查順序 ──
def test_n21a_same_request_id_replays_without_resending(client, session, smtp):
    _api_prep(session)
    body = _body()
    first = client.post("/api/auto-mail/run-now", json=body).json()
    again = client.post("/api/auto-mail/run-now", json=body)        # 斷網重送：expected_last_run_id 已過期
    assert again.status_code == 200 and again.json()["replayed"] is True and first["replayed"] is False
    assert again.json()["run_id"] == first["run_id"] and again.json()["sent"] == 3 and smtp.calls == 3
    assert [d["status"] for d in again.json()["details"]] == ["ok", "ok", "ok"]
    assert session.query(AuditLog).filter_by(action="auto_mail_run_now").count() == 1


def test_n21a_same_request_id_while_sending_is_in_progress(client, session, smtp):
    _api_prep(session)
    body = _body()
    got = []
    smtp.script[1] = lambda: got.append(client.post("/api/auto-mail/run-now", json=body))
    assert client.post("/api/auto-mail/run-now", json=body).status_code == 200
    assert got[0].status_code == 409 and got[0].json()["code"] == "in_progress" and smtp.calls == 3


def test_n21a_two_tabs_only_one_sends(session, smtp, factory, monkeypatch):
    _prep(session)
    out = _race(monkeypatch, [factory, factory], expected_last_run_id=None)
    assert smtp.calls == 3 and sum(1 for o in out if "code" in o) == 1


def test_n21a_stalled_hit_is_reconciled_first(session, smtp):
    _prep(session)
    smtp.script[2] = Killed()
    with pytest.raises(Killed):
        automail.run_now(session, MON, "admin", request_id="rid-1", expected_last_run_id=None)
    session.rollback()
    res = automail.run_now(session, MON.replace(hour=9), "admin", request_id="rid-1", expected_last_run_id=None)
    assert res["replayed"] is True and res["run_status"] == "interrupted" and res["incomplete"] is True
    assert _claim(session) == "interrupted" and smtp.calls == 2


# ── 21b. 409 代碼與 can_force ──
def test_n21b_need_reload_without_new_fields(client, session, smtp):
    _api_prep(session)
    for body in ({"confirm": True}, {"confirm": True, "request_id": "x"},
                 {"confirm": True, "expected_last_run_id": None},
                 {"confirm": True, "request_id": "", "expected_last_run_id": None}):
        r = client.post("/api/auto-mail/run-now", json=body)
        assert r.status_code == 400 and r.json()["code"] == "need_reload", body
    assert smtp.calls == 0


def test_n21b_stale_view_already_claimed_request_conflict(client, session, smtp):
    _api_prep(session)
    body = _body()
    first = client.post("/api/auto-mail/run-now", json=body).json()
    stale = _run_now_api(client, force=True).json()
    assert stale["code"] == "stale_view" and stale["last_run_id"] == first["run_id"]
    done = _run_now_api(client, expected_last_run_id=first["run_id"])
    assert done.status_code == 409
    j = done.json()
    assert j["code"] == "already_claimed" and j["can_force"] is True and isinstance(j["detail"], str)
    assert set(j) == {"detail", "code", "can_force", "run_id", "last_run_id", "counts"}
    session.query(MailRun).update({"by_user": "someone-else"})
    session.commit()
    c = client.post("/api/auto-mail/run-now", json=body).json()
    assert c["code"] == "request_conflict" and c["run_id"] is None and not any(c["counts"].values())
    assert smtp.calls == 3


@pytest.mark.rules_gate
def test_n21b_rules_stale(client, session, smtp, monkeypatch):
    _api_prep(session)
    monkeypatch.setattr(automail, "_rules_stale", lambda db: "規則版本不同")
    j = _run_now_api(client, force=True).json()
    assert j["code"] == "rules_stale" and j["can_force"] is False and smtp.calls == 0


def test_n21b_interrupted_week_cannot_be_forced(session, smtp):
    _prep(session)
    smtp.script[2] = OSError("connection reset")
    automail.tick(session, MON)
    assert _claim(session) == "interrupted"
    for force in (False, True):
        b = _refused(session, MON.replace(hour=9), force=force)
        assert b["code"] == "already_claimed" and b["can_force"] is False
        assert b["counts"] == {"sent": 1, "pending": 1, "uncertain": 1, "failed": 0, "in_flight": 0} and "補寄" in b["detail"]
    assert smtp.calls == 2


def test_n21b_legacy_interrupted_can_be_forced(session, smtp):
    _prep(session)
    automail.try_claim(session, WEEK, "interrupted")
    b = _refused(session, MON.replace(hour=9))
    assert b["can_force"] is True and "不確定" in b["detail"]
    assert automail.run_now(session, MON.replace(hour=9), "admin", force=True)["sent"] == 3


# ── 22a. 測試模式鏈中斷後關掉測試模式 ──
def test_n22a_test_mode_chain_can_be_forced_after_switching_off(session, smtp):
    _prep(session, test_mode=True, test_addresses="t1@corp.test")
    smtp.script[2] = OSError("reset")
    automail.tick(session, MON)
    smtp.script.clear()
    assert _refused(session, MON.replace(hour=9), force=True)["can_force"] is False
    automail.save_settings(session, {"test_mode": False})
    b = _refused(session, MON.replace(hour=9))
    assert b["can_force"] is True and "測試模式" in b["detail"]
    assert automail.run_now(session, MON.replace(hour=9), "admin", force=True)["sent"] == 3
    assert any("qiaofeng@corp.test" in m["to"] for m in smtp.sent) and _claim(session) == "sent"


def test_n22a_formal_chain_then_test_mode_on_stays_blocked(session, smtp):
    _prep(session)
    smtp.script[2] = OSError("reset")
    automail.tick(session, MON)
    automail.save_settings(session, {"test_mode": True, "test_addresses": "t1@corp.test"})
    assert _refused(session, MON.replace(hour=9), force=True)["can_force"] is False and smtp.calls == 2


# ── 22d. 2.13 交叉核對表（自動寄信可走到的列；1、3、9 見 test_n21_*，16 見 test_n22i_*）──
def _row(client, session, smtp, status, run_status, states, claim, inc, new):
    assert status.status_code == 200, status.text
    j = status.json()
    assert (j["run_status"], j["incomplete"], j["can_new_request"]) == (run_status, inc, new)
    assert _states(session, j["run_id"]) == states and _claim(session, automail.iso_week(dt.date.today())) == claim
    return j


def test_n22d_row2_busy_after_open_finish_ok(client, session, smtp, lock, monkeypatch):
    _api_prep(session)
    smtp.noop_hook = lambda n: lock.hold()
    real = mailrun.finish_run
    monkeypatch.setattr(mailrun, "finish_run", lambda *a, **kw: (lock.release(), real(*a, **kw))[1])
    _row(client, session, smtp, _run_now_api(client), "aborted", ["pending"] * 3, "error", True, True)
    b = _run_now_api(client, expected_last_run_id=_runs(session)[-1].id).json()
    assert b["code"] == "already_claimed" and b["can_force"] is True


def test_n22d_row4_smtp_down(client, session, smtp):
    _api_prep(session)
    smtp.connect_error = OSError("connection refused")
    j = _row(client, session, smtp, _run_now_api(client), "aborted", ["failed"] * 3, "retry", True, True)
    assert "連不到 SMTP" in j["error"] and j["record"]["error"] == j["error"]


def test_n22d_row5_smtp_down_and_finish_busy(client, session, smtp, lock, monkeypatch):
    _api_prep(session)
    smtp.connect_error = OSError("connection refused")
    real = mailrun.finish_run
    monkeypatch.setattr(mailrun, "finish_run", lambda *a, **kw: (lock.hold(), real(*a, **kw))[1])
    r = _run_now_api(client)
    lock.release()
    assert r.status_code == 503 and r.json()["code"] == "busy_locked", r.text
    run = _runs(session)[-1]
    assert run.status == "sending" and run.error_kind is None and _states(session, run.id) == ["pending"] * 3
    assert _claim(session, automail.iso_week(dt.date.today())) == "running"


def test_n22d_row6_all_sent(client, session, smtp):
    _api_prep(session)
    j = _row(client, session, smtp, _run_now_api(client), "done", ["ok"] * 3, "sent", False, False)
    assert (j["sent"], j["record_pending"], j["is_stale"], j["last_run_id"]) == (3, False, False, j["run_id"])
    assert all(d["item_key"] and d["status"] == "ok" for d in j["details"]) and j["by_dept"]


def test_n22d_row7_audit_busy(client, session, smtp, monkeypatch):
    _api_prep(session)
    monkeypatch.setattr(security, "log_audit", _raise_busy)
    j = _row(client, session, smtp, _run_now_api(client), "done", ["ok"] * 3, "sent", False, False)
    assert j["record_pending"] is True


def test_n22d_row8_stopped_midway(client, session, smtp):
    _api_prep(session)
    smtp.script[2] = OSError("reset")
    j = _row(client, session, smtp, _run_now_api(client), "aborted", ["ok", "uncertain", "pending"],
             "interrupted", True, False)
    assert (j["sent"], j["uncertain"], j["pending"], j["failed"]) == (1, 1, 1, 0)


def test_n22d_row10_all_refused(client, session, smtp):
    _api_prep(session)
    smtp.script = {i: smtplib.SMTPRecipientsRefused({"x": (550, b"no")}) for i in (1, 2, 3)}
    j = _row(client, session, smtp, _run_now_api(client), "done", ["failed"] * 3, "error", False, True)
    assert j["failed"] == 3 and _last_sent(session) is None


def test_n22d_row11_partial(client, session, smtp):
    _api_prep(session)
    smtp.script[1] = {"lead@corp.test": (550, b"no")}
    j = _row(client, session, smtp, _run_now_api(client), "done", ["partial", "ok", "ok"], "sent", False, False)
    assert (j["sent"], j["failed"], j["partial"]) == (2, 0, 1)


# （第 12、13 列見 test_n21a_*、test_n21b_*）


# ── 22e. 舊版認領（tick）──
def test_n22e_legacy_claim_over_threshold(session, smtp):
    _prep(session)
    automail.try_claim(session, WEEK, "running", MON)
    assert automail.tick(session, MON.replace(minute=29))["action"] == "idle"
    assert automail.tick(session, MON.replace(minute=31))["action"] == "interrupted"
    automail.tick(session, MON.replace(minute=45))
    assert len(automail.get_state(session)["missed"]) == 1 and len(smtp.alerts) == 1 and smtp.calls == 0
    assert session.query(AuditLog).filter_by(action="auto_mail_interrupted").count() == 1


def test_n22e_legacy_claim_without_time_untouched(session, smtp):
    _prep(session)
    automail.try_claim(session, WEEK, "running")
    assert automail.tick(session, MON.replace(hour=11))["action"] == "idle"
    assert _claim(session) == "running" and smtp.alerts == []


def test_n22e_claim_with_fresh_run_is_not_legacy(session, smtp, factory, monkeypatch):
    _prep(session)
    now = {"t": MON}
    monkeypatch.setattr(automail, "_clock", lambda start: (lambda: now["t"]))
    seen = []

    def _later():
        now["t"] = MON.replace(minute=50)

    def _tick():
        with factory() as other:
            seen.append((automail.tick(other, MON.replace(minute=55))["action"], automail.claim_status(other, WEEK)))

    smtp.script = {1: _later, 3: _tick}
    assert automail.tick(session, MON)["result"]["sent"] == 3
    assert seen == [("idle", "running")]


# ── 22f. 停用排程執行緒：讀取端只計算、不改資料庫 ──
def test_n22f_auto_read_endpoints_report_stale_without_writing(client, session, smtp):
    assert automail.thread_disabled()
    now = dt.datetime.now()
    _api_prep(session)
    smtp.script[2] = Killed()
    with pytest.raises(Killed):
        automail.run_now(session, now - dt.timedelta(minutes=40), "admin")
    session.rollback()
    before = (_runs(session), _states(session, _runs(session)[-1].id), _claim(session, automail.iso_week(now.date())))
    v = client.get("/api/auto-mail").json()
    assert v["this_week_status"] == "running" and v["this_week_stale"] is True
    assert v["last_run_id"] == before[0][-1].id
    for rec in (v["state"]["last_run"], v["state"]["history"][0]):
        assert rec["is_stale"] is True and rec["run_status"] == "sending" and rec["incomplete"] is True
        assert (rec["sent"], rec["pending"], rec["uncertain"]) == (1, 1, 1)   # 停滯輪寄到一半那封算不確定（設計 2.7）
    assert client.get("/api/auto-mail/alerts").status_code == 200
    assert client.get("/api/health").status_code == 200
    assert (_runs(session), _states(session, before[0][-1].id),
            _claim(session, automail.iso_week(now.date()))) == before


def test_n22f_this_week_stale_false_for_fresh_and_untimed_claim(client, session, smtp):
    _api_prep(session)
    automail.try_claim(session, automail.iso_week(dt.date.today()), "running")
    v = client.get("/api/auto-mail").json()
    assert v["this_week_stale"] is False and v["last_run_id"] is None


# ── 22g. 2.15 標「改」與「本版補」（自動寄信）──
def test_n22g_oserror_is_uncertain_and_stops(session, smtp):
    _prep(session)
    smtp.script[1] = OSError("boom")
    r = automail.tick(session, MON)["result"]
    assert smtp.calls == 1 and _states(session, r["run_id"]) == ["uncertain", "pending", "pending"]
    assert _claim(session) == "error" and _last_sent(session) is None
    assert "沒有寄出" not in smtp.alerts[0]["body"]


def test_n22g_presend_write_failure_sends_nothing_more(session, smtp, monkeypatch):
    _prep(session)
    monkeypatch.setattr(mailrun, "before_send", _raise_busy)
    r = automail.tick(session, MON)["result"]
    assert smtp.calls == 0 and r["pending"] == 3 and _claim(session) == "error"


def test_n22g_unexpected_error_after_open_tick_swallows(session, smtp, monkeypatch):
    _prep(session)

    def _boom(*a, **kw):
        raise RuntimeError("boom")

    monkeypatch.setattr(mailrun, "_send_one", _boom)
    r = automail.tick(session, MON)
    run = _runs(session)[-1]
    assert r["action"] == "send" and run.status == "aborted" and run.lock_key is None
    assert _claim(session) == "error" and [a["key"] for a in _alerts(session)] == ["run:%d" % run.id]


def test_n22g_unexpected_error_after_open_run_now_raises(session, smtp, monkeypatch):
    _prep(session)

    def _boom(*a, **kw):
        raise RuntimeError("boom")

    monkeypatch.setattr(mailrun, "_send_one", _boom)
    with pytest.raises(RuntimeError):
        automail.run_now(session, MON, "admin")
    session.rollback()
    assert _runs(session)[-1].status == "aborted" and len(smtp.alerts) == 1


def test_n22g_build_error_tick_does_four_things(session, smtp, monkeypatch):
    _prep(session)
    monkeypatch.setattr(automail.query, "find", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("exploded")))
    r = automail.tick(session, MON)
    assert r["action"] == "send" and "exploded" in r["result"]["error"] and _claim(session) == "error"
    st = automail.get_state(session)
    assert "exploded" in st["last_run"]["error"] and st["missed"] == [] and _runs(session) == []
    assert len(smtp.alerts) == 1 and "沒有寄出" in smtp.alerts[0]["subject"]
    assert session.query(AuditLog).filter_by(action="auto_mail_run").count() == 1


def test_n22g_build_error_run_now_leaves_claim_alone(session, smtp, monkeypatch):
    _prep(session)
    with monkeypatch.context() as m:
        m.setattr(automail, "build_jobs", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("exploded")))
        with pytest.raises(RuntimeError):
            automail.run_now(session, MON - dt.timedelta(hours=1), "admin")
    assert _claim(session) is None and smtp.calls == 0
    assert automail.tick(session, MON)["result"]["sent"] == 3


def test_n22g_sample_includes_skipped_as_pending_and_no_lock(session, smtp):
    _prep(session)
    from webvuln.models import User
    session.query(User).filter_by(username="u2").update({"email": None})
    session.commit()
    s = automail.sample_test(session, MON, "admin", ["t1@corp.test"], test_auto_mail.DEPT)
    run = _runs(session)[-1]
    assert (run.kind, run.lock_key, run.trigger, run.test_mode) == ("test", None, "test", True)
    assert s["sent"] == 2 and s["skipped"] == 0 and _claim(session) is None and _alerts(session) == []


def test_n22g_state_records_carry_run_id_and_view_aggregates(client, session, smtp):
    _api_prep(session)
    appsettings.set_json(session, automail.STATE_KEY, {
        "last_run": {"week": "2026-W01", "at": "2026-01-05T08:00:00", "sent": 9},
        "history": [{"week": "2026-W01", "at": "2026-01-05T08:00:00", "sent": 9}]})
    run_id = _run_now_api(client).json()["run_id"]
    client.post("/api/auto-mail/test-run", json={"to": "t1@corp.test"})
    client.post("/api/auto-mail/test", json={"to": "t1@corp.test", "department": test_auto_mail.DEPT})
    session.rollback()
    assert [x.get("run_id") for x in automail.get_state(session)["history"]][1] == run_id
    v = client.get("/api/auto-mail").json()["state"]
    assert v["last_run"]["run_id"] == run_id
    assert [h.get("trigger") for h in v["history"]] == ["test_run", "run_now", None]   # 範例測試不列、舊紀錄保留
    assert [s["kind"] for s in v["history"][1]["summary"]] == ["inventory", "dunning"]


def test_n22g_missed_and_retry_need_no_force(session, smtp):
    _prep(session)
    smtp.connect_error = OSError("down")
    automail.tick(session, MON)
    assert _claim(session) == "retry" and _alerts(session) == []
    smtp.connect_error = None
    assert automail.run_now(session, MON.replace(minute=2), "admin")["sent"] == 3


def test_n22g_retry_tick_opens_new_run(session, smtp):
    _prep(session)
    smtp.connect_error = OSError("down")
    automail.tick(session, MON)
    smtp.connect_error = None
    assert automail.tick(session, MON.replace(minute=5))["action"] == "idle"
    assert automail.tick(session, MON.replace(minute=10))["result"]["sent"] == 3
    assert [r.status for r in _runs(session)] == ["aborted", "done"] and _alerts(session) == []
    assert _claim(session) == "sent"


def test_n22g_alert_backfilled_after_restart(session, smtp, monkeypatch):
    """寄完、還沒來得及發告警就重啟：之後的 tick 由資料補建，且只建一次。"""
    _prep(session)
    smtp.script[2] = smtplib.SMTPRecipientsRefused({"x": (550, b"no")})
    with monkeypatch.context() as m:
        m.setattr(automail, "_alert_for_run", lambda *a, **k: None)
        automail.tick(session, MON)
    assert _alerts(session) == []
    automail.tick(session, MON.replace(minute=5))
    automail.tick(session, MON.replace(minute=6))
    assert [a["key"] for a in _alerts(session)] == ["run:%d" % _runs(session)[-1].id] and len(smtp.alerts) == 1


# ── 22i. 停用排程執行緒：run_now 自己先對帳 ──
def test_n22i_run_now_reconciles_legacy_claim(client, session, smtp):
    _api_prep(session)
    week = automail.iso_week(dt.date.today())
    automail.try_claim(session, week, "running", dt.datetime.now() - dt.timedelta(minutes=31))
    j = _run_now_api(client).json()
    assert j["code"] == "already_claimed" and j["can_force"] is True and smtp.calls == 0
    assert _claim(session, week) == "interrupted" and len(smtp.alerts) == 1
    assert _run_now_api(client, force=True).json()["sent"] == 3


def test_n22i_run_now_untimed_or_fresh_legacy_claim_is_in_progress(client, session, smtp):
    _api_prep(session)
    automail.try_claim(session, automail.iso_week(dt.date.today()), "running")
    j = _run_now_api(client, force=True).json()
    assert j["code"] == "in_progress" and smtp.calls == 0


def test_n22i_last_week_unfinished_chain_does_not_block_this_week(session, smtp):
    _prep(session)
    _killed_round(session, smtp)
    nxt = MON + dt.timedelta(days=7)
    automail.try_claim(session, NEXT_WEEK, "error")
    b = _refused(session, nxt)
    assert b["code"] == "already_claimed" and b["can_force"] is True
    assert automail.run_now(session, nxt, "admin", force=True)["sent"] >= 2


# ── F1 重送同一識別碼、對帳遇忙（獨立審查 M1）──
def test_f1_run_now_replay_busy_reconcile_reports_run(client, session, smtp, lock):
    _api_prep(session)
    body = _body()
    smtp.script[2] = Killed()                       # 第 1 封已寄出、第 2 封寄送中程序被砍
    with pytest.raises(Killed):
        automail.run_now(session, dt.datetime.now(), "(未登入)", request_id=body["request_id"],
                         expected_last_run_id=None)
    session.rollback()
    smtp.script.clear()
    run_id = _runs(session)[-1].id
    session.query(MailRun).update({"heartbeat_at": dt.datetime.now() - dt.timedelta(minutes=31)})
    session.commit()
    lock.hold()
    try:
        r = client.post("/api/auto-mail/run-now", json=body)
    finally:
        lock.release()
    j = r.json()
    assert r.status_code == 409 and j["code"] == "in_progress" and j["is_stale"] is True, r.text
    assert j["run_id"] == run_id and "沒有寄出任何信件" not in j["detail"] and smtp.calls == 2
    h = client.get("/api/mail-runs/%d" % run_id).json()          # 筆數＝寄送紀錄的筆數（R11）
    assert j["counts"] == {"sent": h["sent"] + h["partial"], "pending": h["pending"],
                           "uncertain": h["uncertain"], "failed": h["failed"] - h["partial"], "in_flight": h["in_flight"]}
    assert j["counts"]["sent"] == 1
    later = client.post("/api/auto-mail/run-now", json=body)        # 鎖放掉後同一識別碼：回放，不重寄
    assert later.status_code == 200 and later.json()["replayed"] is True, later.text
    assert later.json()["run_status"] == "interrupted" and smtp.calls == 2


# ── F2 停滯但還沒對帳的輪：寄送中那一封算不確定（第二輪審查 N1，設計 2.7、R11）──
def test_f2_stale_unreconciled_auto_run_same_counts_everywhere(client, session, smtp, lock):
    _api_prep(session)
    body = _body()
    smtp.script[2] = Killed()
    with pytest.raises(Killed):
        automail.run_now(session, dt.datetime.now(), "(未登入)", request_id=body["request_id"],
                         expected_last_run_id=None)
    session.rollback()
    smtp.script.clear()
    run_id = _runs(session)[-1].id
    session.query(MailRun).update({"heartbeat_at": dt.datetime.now() - dt.timedelta(minutes=31)})
    session.commit()

    def _pick(v):
        return (v["sent"] + v["partial"], v["pending"], v["uncertain"])

    lock.hold()                                        # 對帳寫不進去
    try:
        r = client.post("/api/auto-mail/run-now", json=body)
        one = client.get("/api/mail-runs/%d" % run_id).json()
        history = client.get("/api/auto-mail").json()["state"]
    finally:
        lock.release()
    c = r.json()["counts"]
    want = (c["sent"], c["pending"], c["uncertain"])
    assert (want[0], want[2]) == (1, 1), r.text
    assert _pick(one) == want
    assert _pick(history["last_run"]) == want
    assert _pick(next(h for h in history["history"] if h.get("run_id") == run_id)) == want


def test_f2_stale_unreconciled_auto_run_banner_and_alert_counts(session, smtp):
    _prep(session)
    run_id = _killed_round(session, smtp)
    now = MON.replace(hour=13)                         # 心跳停在 08:00，已停滯、還沒對帳
    pending = len(_states(session, run_id)) - 2
    texts = "".join(x["text"] for x in automail.alert_banner(session, now))
    assert "（已寄出 1、未寄 %d、不確定 1）" % pending in texts, texts
    automail._alert_for_run(session, automail.get_settings(session), WEEK, now, run_id)
    session.commit()
    assert "已寄出 1 封、未寄 %d 封、不確定 1 封" % pending in smtp.alerts[-1]["body"], smtp.alerts[-1]


# ── F3：寄送中（未停滯）的那一封另外算 ──
def _quad(v):
    p = v.get("partial", 0)
    return (v["sent"] + p, v["pending"] + v["failed"] - p, v["uncertain"], v.get("in_flight", 0))


def test_f3_auto_in_flight_until_stale(session, smtp):
    _prep(session)
    run_id = _killed_round(session, smtp)

    def _all(now):
        run = automail._run_row(session, run_id)
        st = automail.state_view(session, now)
        hist = next(h for h in st["history"] if h.get("run_id") == run_id)
        return [_quad(automail.run_summary(session, run, now)), _quad(st["last_run"]), _quad(hist),
                _quad(automail._in_progress(session, run_id, now).body["counts"])]

    now = MON.replace(minute=10)
    assert _all(now) == [(1, 1, 0, 1)] * 4
    assert "寄送中 1" in automail._in_progress(session, run_id, now).body["detail"]
    assert "寄送中 1" in automail._unsent_detail(session, WEEK, "running", now)
    later = MON.replace(hour=13)
    assert _all(later) == [(1, 1, 1, 0)] * 4
    automail._reconcile(session, automail.get_settings(session), later)
    session.commit()
    assert _all(later) == [(1, 1, 1, 0)] * 4 and smtp.calls == 2


def test_f3_auto_busy_503_sent_count_never_drops(client, session, smtp, lock):
    _api_prep(session)
    smtp.script[2] = lambda: lock.hold() or {}
    body = _body()
    r = client.post("/api/auto-mail/run-now", json=body)
    lock.release()
    assert r.status_code == 503 and r.json()["counts"]["sent"] == 2, r.text
    want = (2, 1, 0, 0)
    run_id = r.json()["run_id"]
    assert _quad(client.get("/api/mail-runs/%d" % run_id).json()) == want
    again = client.post("/api/auto-mail/run-now", json=body)
    assert again.status_code == 409 and _quad(again.json()["counts"]) == want, again.text
    assert _quad(client.get("/api/auto-mail").json()["state"]["last_run"]) == want
    forced = client.post("/api/auto-mail/run-now", json=_body(force=True, expected_last_run_id=run_id))
    assert forced.status_code == 409 and smtp.calls == 2, forced.text
    later = dt.datetime.now() + dt.timedelta(minutes=31)
    automail._reconcile(session, automail.get_settings(session), later)
    session.commit()
    assert _states(session, run_id) == ["ok", "ok", "pending"]
    assert _quad(client.get("/api/mail-runs/%d" % run_id).json()) == want and smtp.calls == 2


def test_f3_only_uncertain_says_maybe_sent(session, smtp):
    _prep(session)
    smtp.script[1] = OSError("connection reset")
    automail.tick(session, MON)
    b = _refused(session, MON.replace(hour=9))
    assert b["counts"]["sent"] == 0 and b["counts"]["uncertain"] == 1 and b["can_force"] is False
    assert b["detail"].startswith("本週可能已寄出一部分（"), b["detail"]
