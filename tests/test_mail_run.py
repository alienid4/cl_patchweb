"""P18 工作單 B：寄信輪次狀態機（設計 2.2～2.5、2.12；驗收 §6 第 3～7、10、21d、22、22e 項）。

假 SMTP、暫存資料庫；遇忙用第二條連線持 BEGIN IMMEDIATE。測試名開頭的 L／R 是 2.12 轉換代號。"""
from __future__ import annotations

import datetime as dt
import smtplib

import pytest
from sqlalchemy import event, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from webvuln import appsettings, automail, mailrun
from webvuln.mailrun import Item, Mail, Result
from webvuln.models import AuditLog, MailLog, MailRun

NOW = dt.datetime(2026, 10, 26, 8, 0)     # 2026-W44 週一
WEEK = "2026-W44"
LAST_WEEK = "2026-W43"
LATE = NOW + dt.timedelta(minutes=31)


@pytest.fixture
def fast_busy(engine):
    """忙碌等待改 50ms，測試不用每次等 5 秒。"""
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


class Smtp:
    """script[i]＝第 i 封 sendmail 的行為：例外就丟、函式就呼叫、其他當回傳值。"""

    def __init__(self, *script):
        self.script, self.calls, self.closed = list(script), [], False
        self.noop_hook = None
        self.noop_code = 250
        self.sock = object()

    def noop(self):
        if self.noop_hook:
            self.noop_hook(len(self.calls))
        return (self.noop_code, b"")

    def sendmail(self, frm, to, msg):
        self.calls.append(list(to))
        act = self.script[len(self.calls) - 1] if len(self.calls) <= len(self.script) else None
        if isinstance(act, BaseException):
            raise act
        if callable(act):
            act = act()
        return act or {}

    def quit(self):
        self.closed = True

    close = quit


def items(*keys):
    return [Item(item_key=k, owner=k, to=k + "@corp.test") for k in keys]


def mails(*keys):
    return {k: Mail("sys@corp.test", [k + "@corp.test"], "body " + k) for k in keys}


def open_auto(db, keys=("a", "b", "c"), rid="r1", week=WEEK, now=NOW, extra=(), **kw):
    return mailrun.open_run(db, kind="auto", week=week, request_id=rid, trigger="schedule", by_user="(自動排程)",
                            now=now, items=items(*keys) + list(extra), **kw)


def send(db, opened, srv, keys=("a", "b", "c"), **kw):
    kw.setdefault("clock", lambda: NOW)
    return mailrun.send_run(db, opened, mails(*keys), lambda: srv, **kw)


def rows(db, run_id):
    return {k: s for k, s in db.execute(select(MailLog.item_key, MailLog.status).where(MailLog.run_id == run_id))}


def run_of(db, run_id):
    return db.execute(select(MailRun.__table__).where(MailRun.id == run_id)).one()


def claim(db, week=WEEK):
    return automail.claim_status(db, week)


def last_sent(db):
    return appsettings.get_json(db, automail.LAST_SENT_KEY, None)


def start(db, opened, key, now=NOW):
    assert mailrun.before_send(db, opened.run_id, opened.owner_token, opened.item_ids[key], now)


def put(db, opened, key, status, now=NOW):
    return mailrun.write_results(db, opened.run_id, [Result(opened.item_ids[key], status)], now)


# ── 認領結果純函式（§6 第 5 項：2.4 表每一列）──
def R(*specs):
    """("a", "ok") 或 (run_id, "a", "sending", active)。"""
    return [(1, s[0], s[1], False) if len(s) == 2 else s for s in specs]


@pytest.mark.parametrize("rows_, kind, test, want", [
    ([], None, False, "sent"),                                                   # 沒有可寄對象
    (R(("a", "skip"), ("b", "skip")), None, False, "sent"),
    (R(("a", "skip")), None, True, "test"),
    (R(("a", "failed"), ("b", "failed")), "smtp", False, "retry"),               # 全部連不上
    (R(("a", "failed")), "config", False, "retry"),
    (R(("a", "failed"), ("b", "failed")), None, False, "error"),                 # 全部拒收
    (R(("a", "pending"), ("b", "pending")), None, False, "error"),               # 0 封寄出後重開
    (R(("a", "uncertain"), ("b", "pending")), "smtp", False, "error"),           # 0 已寄、有不確定
    (R(("a", "sending")), None, False, "error"),                                 # 非進行中的 sending
    (R(("a", "ok"), ("b", "pending")), None, False, "interrupted"),              # 部分寄出後停手
    (R(("a", "partial"), ("b", "uncertain")), None, False, "interrupted"),
    (R(("a", "ok"), ("b", "failed")), None, False, "sent"),                      # 其餘只剩 failed
    (R(("a", "ok"), ("b", "failed")), None, True, "test"),
    (R(("a", "confirmed"), ("b", "skip")), None, False, "sent"),
    (R((1, "a", "ok", False), (2, "a", "failed", False)), None, False, "sent"),  # 鏈上任一輪已寄
    (R((1, "a", "pending", False), (2, "a", "skip", False)), None, False, "sent"),
])
def test_claim_result_table(rows_, kind, test, want):
    assert mailrun.claim_result(rows_, kind, test) == want


def test_best_state_active_sending_is_not_uncertain():
    assert mailrun.best_states([(1, "a", "sending", True)]) == {"a": "pending"}
    assert mailrun.best_states([(1, "a", "uncertain", False), (2, "a", "failed", False)]) == {"a": "uncertain"}


# ── 開輪：R1、L1、L2、L2b ──
def test_R1_L1_L2_L2b_open_run(session):
    o = open_auto(session, keys=("a",), extra=[Item("s", status="skip", error="查無信箱"),
                                               Item("f", status="failed", error="組信失敗")])
    run = run_of(session, o.run_id)
    assert rows(session, o.run_id) == {"a": "pending", "s": "skip", "f": "failed"}
    assert (run.status, run.lock_key, run.root_run_id, run.request_id) == ("sending", "auto", o.run_id, "r1")
    assert run.owner_token == o.owner_token and run.heartbeat_at == NOW and o.pending == ["a"]
    assert run.claim_raw == "running|2026-10-26T08:00:00" == automail._claim_raw(session, WEEK)
    err = session.execute(select(MailLog.error).where(MailLog.item_key == "f")).scalar()
    assert err == "組信失敗"


@pytest.mark.parametrize("status", ["sending", "ok", "partial", "uncertain", "confirmed"])
def test_reject_initial_status(session, status):
    with pytest.raises(ValueError):
        open_auto(session, keys=(), extra=[Item("x", status=status)])
    assert session.execute(select(MailRun.id)).first() is None and claim(session) is None


def test_open_refusals_leave_nothing(session):
    o = open_auto(session)
    with pytest.raises(mailrun.DuplicateRequest) as e:
        open_auto(session, week=LAST_WEEK)
    assert e.value.run_id == o.run_id
    with pytest.raises(mailrun.LockHeld):
        open_auto(session, rid="r2", week=LAST_WEEK)
    assert claim(session, LAST_WEEK) is None
    send(session, o, Smtp())
    with pytest.raises(mailrun.ClaimTaken):          # 本週已處理、沒給 may_claim
        open_auto(session, rid="r3")

    def _check(db):
        raise KeyError("stale_view")

    with pytest.raises(KeyError):
        open_auto(session, rid="r4", may_claim=lambda raw: True, check=_check)
    assert claim(session) == "sent" and len(session.execute(select(MailRun.id)).all()) == 1
    open_auto(session, rid="r5", may_claim=lambda raw: True)
    assert claim(session) == "running"


def test_running_claim_is_never_taken(session):
    automail.try_claim(session, WEEK, "running")     # 舊版沒帶時間的 running
    with pytest.raises(mailrun.ClaimTaken):
        open_auto(session, may_claim=lambda raw: True)
    assert session.execute(select(MailRun.id)).first() is None


def test_open_busy_leaves_nothing(session, lock):
    lock.hold()
    with pytest.raises(OperationalError, match="locked"):
        open_auto(session)
    lock.release()
    assert session.execute(select(MailRun.id)).first() is None and claim(session) is None
    assert session.execute(select(MailLog.id)).first() is None


def test_test_kind_takes_no_lock_and_no_claim(session):
    for rid in ("t1", "t2"):
        mailrun.open_run(session, kind="test", request_id=rid, trigger="test", by_user="su", now=NOW,
                         items=items("a"), test_mode=True)
    assert claim(session) is None
    assert [r.lock_key for r in session.execute(select(MailRun.__table__))] == [None, None]


# ── 寄前 L3、寄後 L5～L8、收尾 R2、R3、L4 ──
def test_L3_before_send_updates_heartbeat(session):
    o = open_auto(session)
    later = NOW + dt.timedelta(minutes=5)
    start(session, o, "a", later)
    assert rows(session, o.run_id)["a"] == "sending" and run_of(session, o.run_id).heartbeat_at == later
    assert session.execute(select(MailLog.attempted_at).where(MailLog.item_key == "a")).scalar() == later


def test_before_send_rejects_wrong_token(session):
    o = open_auto(session)
    assert not mailrun.before_send(session, o.run_id, "別人", o.item_ids["a"], LATE)
    assert rows(session, o.run_id)["a"] == "pending" and run_of(session, o.run_id).heartbeat_at == NOW


@pytest.mark.parametrize("status", ["ok", "partial", "failed", "uncertain"])
def test_L5_to_L8_write_result(session, status):
    o = open_auto(session)
    start(session, o, "a")
    assert put(session, o, "a", status) == 1 and rows(session, o.run_id)["a"] == status
    assert claim(session) == "running"               # 本輪還在寄，不重算


@pytest.mark.parametrize("src", ["pending", "ok", "partial", "failed", "skip", "uncertain", "confirmed"])
@pytest.mark.parametrize("dst", ["ok", "uncertain"])
def test_reject_result_unless_sending(session, src, dst):
    o = open_auto(session, keys=("a",))
    session.execute(MailLog.__table__.update().values(status=src))
    session.commit()
    assert put(session, o, "a", dst) == 0 and rows(session, o.run_id)["a"] == src


@pytest.mark.parametrize("dst", ["pending", "sending", "skip", "confirmed"])
def test_reject_result_status(session, dst):
    o = open_auto(session)
    start(session, o, "a")
    with pytest.raises(ValueError):
        put(session, o, "a", dst)
    assert rows(session, o.run_id)["a"] == "sending"


@pytest.mark.parametrize("src", ["sending", "ok", "failed", "skip", "uncertain", "confirmed"])
def test_reject_before_send_unless_pending(session, src):
    o = open_auto(session, keys=("a",))
    session.execute(MailLog.__table__.update().values(status=src))
    session.commit()
    assert not mailrun.before_send(session, o.run_id, o.owner_token, o.item_ids["a"], NOW)
    assert rows(session, o.run_id)["a"] == src


def test_R3_all_sent(session):
    o = open_auto(session)
    srv, progress, started = Smtp(), {}, []
    assert send(session, o, srv, progress=progress, on_send_start=lambda: started.append(len(srv.calls)))
    run = run_of(session, o.run_id)
    assert (run.status, run.lock_key, run.finished_at, run.error_kind) == ("done", None, NOW, None)
    assert set(rows(session, o.run_id).values()) == {"ok"} and claim(session) == "sent"
    assert last_sent(session) == "2026-10-26T08:00:00" and srv.closed and started == [0]
    assert progress == {"sent": 3, "failed": 0, "uncertain": 0, "pending": 0}


def test_test_mode_does_not_write_last_sent(session):
    o = open_auto(session, test_mode=True)
    send(session, o, Smtp())
    assert claim(session) == "test" and last_sent(session) is None


def test_L6_L7_rejections_continue(session):
    o = open_auto(session)
    srv = Smtp({"x@corp.test": (550, b"no")}, smtplib.SMTPRecipientsRefused({}))
    send(session, o, srv)
    assert rows(session, o.run_id) == {"a": "partial", "b": "failed", "c": "ok"} and len(srv.calls) == 3
    assert run_of(session, o.run_id).status == "done" and claim(session) == "sent"


@pytest.mark.parametrize("exc", [smtplib.SMTPSenderRefused(550, b"no", "a"), smtplib.SMTPDataError(554, b"no"),
                                 ValueError("bad header")])
def test_all_rejected_is_error_not_sent(session, exc):
    o = open_auto(session, keys=("a",))
    send(session, o, Smtp(exc), keys=("a",))
    assert rows(session, o.run_id) == {"a": "failed"} and run_of(session, o.run_id).status == "done"
    assert claim(session) == "error" and last_sent(session) is None


@pytest.mark.parametrize("exc", [smtplib.SMTPServerDisconnected("gone"), TimeoutError("slow"), OSError("net")])
def test_disconnect_marks_uncertain_and_stops(session, exc):
    """§6 第 7 項：第 2 封斷線 → 該封不確定、之後仍是 pending、sendmail 不再呼叫。"""
    o = open_auto(session)
    srv = Smtp(None, exc)
    send(session, o, srv)
    assert rows(session, o.run_id) == {"a": "ok", "b": "uncertain", "c": "pending"} and len(srv.calls) == 2
    assert run_of(session, o.run_id).status == "aborted" and claim(session) == "interrupted" and srv.closed


def test_noop_421_stops_before_marking_sending(session):
    """§6 第 7 項：主機回 421 後 sock 仍非空，noop 擋下，下一封不得標 sending。"""
    o = open_auto(session)
    srv = Smtp()
    srv.noop_hook = lambda sent: setattr(srv, "noop_code", 421 if sent else 250)
    send(session, o, srv)
    assert srv.sock is not None and len(srv.calls) == 1
    assert rows(session, o.run_id) == {"a": "ok", "b": "pending", "c": "pending"}
    assert session.execute(select(MailLog.attempted_at).where(MailLog.item_key == "b")).scalar() is None
    assert claim(session) == "interrupted"


def test_L4_R2_smtp_connect_failure(session):
    o = open_auto(session)

    def _down():
        raise OSError("refused")

    mailrun.send_run(session, o, mails("a", "b", "c"), _down, clock=lambda: NOW)
    run = run_of(session, o.run_id)
    assert set(rows(session, o.run_id).values()) == {"failed"}
    assert (run.status, run.error_kind, run.lock_key) == ("aborted", "smtp", None)
    assert automail._claim_raw(session, WEEK) == "retry|2026-10-26T08:00:00"


def test_config_error_does_not_connect(session):
    o = open_auto(session)
    mailrun.send_run(session, o, {}, None, clock=lambda: NOW, config_error="未啟用")
    assert run_of(session, o.run_id).error_kind == "config" and claim(session) == "retry"


def test_no_pending_rows_does_not_connect(session):
    o = open_auto(session, keys=(), extra=[Item("f", status="failed", error="組信失敗")])

    def _never():
        raise AssertionError("不該連郵件主機")

    mailrun.send_run(session, o, {}, _never, clock=lambda: NOW)
    assert run_of(session, o.run_id).status == "done" and claim(session) == "error"


def test_finish_rejects_second_close(session):
    """done → aborted 不允許。"""
    o = open_auto(session)
    send(session, o, Smtp())
    assert not mailrun.finish_run(session, o.run_id, o.owner_token, LATE, fail_pending=("smtp", "x"))
    run = run_of(session, o.run_id)
    assert (run.status, run.error_kind, run.finished_at) == ("done", None, NOW)


def test_unexpected_exception_closes_round_and_reraises(session, monkeypatch):
    o = open_auto(session)
    monkeypatch.setattr(mailrun, "_send_one", lambda *a: (_ for _ in ()).throw(RuntimeError("boom")))
    with pytest.raises(RuntimeError):
        send(session, o, Smtp())
    assert run_of(session, o.run_id).status == "aborted" and rows(session, o.run_id)["a"] == "sending"
    assert claim(session) == "error"


# ── 遇忙（§6 第 3、4、6 項）──
def test_first_before_send_busy_sends_nothing(session, lock):
    o = open_auto(session)
    srv = Smtp()
    srv.noop_hook = lambda sent: lock.hold()
    with pytest.raises(OperationalError):
        send(session, o, srv)
    lock.release()
    assert srv.calls == [] and run_of(session, o.run_id).status == "sending" and claim(session) == "running"


def test_first_before_send_busy_then_finish_ok_is_error(session, lock, monkeypatch):
    o = open_auto(session)
    real = mailrun.before_send

    def _busy_once(*a, **k):
        lock.hold()
        try:
            return real(*a, **k)
        finally:
            lock.release()

    monkeypatch.setattr(mailrun, "before_send", _busy_once)
    srv = Smtp()
    assert send(session, o, srv)
    assert srv.calls == [] and set(rows(session, o.run_id).values()) == {"pending"}
    assert run_of(session, o.run_id).status == "aborted" and claim(session) == "error"


def test_post_send_busy_is_carried_to_next_write(session, lock):
    """§6 第 3 項。"""
    o = open_auto(session)
    srv = Smtp(lambda: lock.hold())
    srv.noop_hook = lambda sent: lock.release()
    send(session, o, srv)
    assert set(rows(session, o.run_id).values()) == {"ok"} and claim(session) == "sent"


def test_post_send_busy_on_last_letter_is_carried_to_finish(session, lock, monkeypatch):
    o = open_auto(session, keys=("a",))
    real = mailrun.finish_run

    def _release_then_finish(*a, **k):
        lock.release()
        return real(*a, **k)

    monkeypatch.setattr(mailrun, "finish_run", _release_then_finish)
    send(session, o, Smtp(lambda: lock.hold()), keys=("a",))
    assert rows(session, o.run_id) == {"a": "ok"} and claim(session) == "sent"


def test_post_send_busy_never_released(session, lock):
    """§6 第 4 項：停止；該封不確定、其餘未寄。"""
    o = open_auto(session)
    srv = Smtp(lambda: lock.hold())
    with pytest.raises(OperationalError):
        send(session, o, srv)
    lock.release()
    assert len(srv.calls) == 1 and srv.closed
    assert rows(session, o.run_id) == {"a": "sending", "b": "pending", "c": "pending"}
    mailrun._UNSAVED.clear()   # 程序重啟：記憶體的寄後結果沒了（沒重啟的情況見下一個測試）
    mailrun.reconcile(session, LATE)
    assert run_of(session, o.run_id).status == "interrupted" and claim(session) == "error"


def test_post_send_busy_reconcile_writes_known_result(session, lock):
    """F3：程序還在時，對帳先補寫已知的寄後結果（503 已說寄出 1，之後不可變少）。"""
    o = open_auto(session)
    srv = Smtp(lambda: lock.hold())
    with pytest.raises(OperationalError):
        send(session, o, srv)
    lock.release()
    mailrun.reconcile(session, LATE)
    assert rows(session, o.run_id) == {"a": "ok", "b": "pending", "c": "pending"}
    assert run_of(session, o.run_id).status == "interrupted" and claim(session) == "interrupted"
    assert not mailrun._UNSAVED.get(o.owner_token)


def test_finish_busy_then_reconcile(session, lock, monkeypatch):
    """§6 第 6 項：收尾遇忙後對帳；0 封成功不得是 sent；心跳新鮮時不動。"""
    o = open_auto(session)
    monkeypatch.setattr(mailrun, "before_send", lambda *a, **k: (lock.hold(), (_ for _ in ()).throw(
        OperationalError("x", {}, Exception("database is locked")))))
    with pytest.raises(OperationalError):
        send(session, o, Smtp())
    lock.release()
    assert mailrun.reconcile(session, NOW + dt.timedelta(minutes=29))["runs"] == []
    assert run_of(session, o.run_id).status == "sending" and claim(session) == "running"
    out = mailrun.reconcile(session, LATE)
    assert out["runs"] == [(o.run_id, "interrupted")] and claim(session) == "error"
    assert not out["week_interrupted"] and last_sent(session) is None


# ── 對帳 R4、R5 ──
def test_R4_reconcile_settled_run_is_done(session):
    o = open_auto(session, keys=("a",))
    start(session, o, "a")
    put(session, o, "a", "ok")
    out = mailrun.reconcile(session, LATE)
    run = run_of(session, o.run_id)
    assert out["runs"] == [(o.run_id, "done")]
    assert (run.status, run.lock_key, run.owner_token, run.finished_at) == ("done", None, None, LATE)
    assert claim(session) == "sent" and last_sent(session) == LATE.isoformat()


def test_R5_reconcile_unsettled_run_is_interrupted(session):
    o = open_auto(session)
    start(session, o, "a")
    put(session, o, "a", "ok")
    out = mailrun.reconcile(session, LATE)
    assert out["runs"] == [(o.run_id, "interrupted")] and claim(session) == "interrupted"
    assert out["week_interrupted"] and out["week_run_id"] == o.run_id
    assert rows(session, o.run_id) == {"a": "ok", "b": "pending", "c": "pending"}   # 不改列


def test_reconcile_all_kinds_and_weeks(session):
    old = open_auto(session, rid="w43", week=LAST_WEEK, now=NOW - dt.timedelta(days=7))
    rem = mailrun.open_run(session, kind="reminders", request_id="m1", trigger="manual", by_user="su", now=NOW,
                           items=items("a"))
    out = mailrun.reconcile(session, LATE)
    assert {r for r, _s in out["runs"]} == {old.run_id, rem.run_id} and not out["week_interrupted"]
    assert claim(session, LAST_WEEK) == "error"
    mailrun.open_run(session, kind="reminders", request_id="m2", trigger="manual", by_user="su", now=LATE,
                     items=items("a"))                       # 鎖已解開


def test_reconcile_terminal_run_with_running_claim(session):
    o = open_auto(session)
    send(session, o, Smtp())
    raw = run_of(session, o.run_id).claim_raw
    assert automail._cas_claim(session, WEEK, "sent", raw)
    mailrun.reconcile(session, NOW)
    assert claim(session) == "sent"


def test_reconcile_idle_does_not_need_write_lock(session, lock):
    open_auto(session)
    lock.hold()
    assert mailrun.reconcile(session, NOW)["runs"] == []


# ── 舊版認領兜底（§6 第 22e 項，對帳本身）──
def test_legacy_claim_over_threshold(session):
    automail.try_claim(session, WEEK, "running", NOW)
    out = mailrun.reconcile(session, LATE)
    assert out == {"runs": [], "legacy": True, "week_interrupted": True, "week_run_id": None}
    assert automail._claim_raw(session, WEEK) == "interrupted"
    assert not mailrun.reconcile(session, LATE)["legacy"]      # 只回報一次


@pytest.mark.parametrize("week, at, now", [
    (WEEK, NOW, NOW + dt.timedelta(minutes=30)),     # 未超過
    (WEEK, None, LATE),                              # 沒帶時間
    (LAST_WEEK, NOW - dt.timedelta(days=7), LATE),   # 只看本週
])
def test_legacy_claim_left_alone(session, week, at, now):
    automail.try_claim(session, week, "running", at)
    assert not mailrun.reconcile(session, now)["legacy"] and claim(session, week) == "running"


def test_claim_with_run_is_not_legacy(session):
    o = open_auto(session)
    session.execute(MailRun.__table__.update().values(heartbeat_at=LATE))
    session.commit()
    assert not mailrun.reconcile(session, LATE)["legacy"] and claim(session) == "running"
    assert run_of(session, o.run_id).status == "sending"


# ── 被接手、新舊輪（§6 第 10、22 項）──
def test_taken_over_sender_cannot_continue_or_close(session):
    o = open_auto(session)
    start(session, o, "a")
    mailrun.reconcile(session, LATE)
    before = run_of(session, o.run_id)
    assert not mailrun.before_send(session, o.run_id, o.owner_token, o.item_ids["b"], LATE)
    assert not mailrun.finish_run(session, o.run_id, o.owner_token, LATE, fail_pending=("smtp", "x"))
    assert run_of(session, o.run_id) == before       # interrupted → aborted／done 都沒發生
    assert rows(session, o.run_id) == {"a": "sending", "b": "pending", "c": "pending"}


def test_old_finish_and_reconcile_do_not_touch_newer_claim(session):
    old = open_auto(session, keys=("a",))
    start(session, old, "a")
    mailrun.reconcile(session, LATE)
    new = open_auto(session, keys=("a",), rid="r2", now=LATE, may_claim=lambda raw: True)
    assert not mailrun.finish_run(session, old.run_id, old.owner_token, LATE)
    put(session, old, "a", "ok", LATE)               # 舊輪回寫：不是最新鏈，不改認領
    assert claim(session) == "running" and rows(session, old.run_id) == {"a": "ok"}
    mailrun.reconcile(session, LATE)
    assert claim(session) == "running" and run_of(session, new.run_id).status == "sending"


def test_R7_late_writeback_of_last_letter_settles(session):
    """§6 第 22 項：接手後末封回寫成功 → 紅旗結清，且寫最近正式寄送時間。"""
    o = open_auto(session, keys=("a", "b"))
    start(session, o, "a")
    put(session, o, "a", "ok")
    start(session, o, "b")
    mailrun.reconcile(session, LATE)
    assert claim(session) == "interrupted" and last_sent(session) is None
    later = LATE + dt.timedelta(minutes=1)
    assert not mailrun.finish_run(session, o.run_id, o.owner_token, later, [Result(o.item_ids["b"], "ok")])
    assert run_of(session, o.run_id).status == "done" and claim(session) == "sent"
    assert last_sent(session) == later.isoformat()


def test_R6_aborted_becomes_done_by_late_writeback(session):
    o = open_auto(session, keys=("a",))
    start(session, o, "a")
    mailrun.finish_run(session, o.run_id, o.owner_token, NOW)
    assert run_of(session, o.run_id).status == "aborted" and claim(session) == "error"
    put(session, o, "a", "ok")
    assert run_of(session, o.run_id).status == "done" and claim(session) == "sent"


# ── 人工確認 L9、L10（條件式更新；端點屬第二段）──
def test_L9_confirm_sending(session):
    o = open_auto(session, keys=("a",))
    start(session, o, "a")
    mailrun.reconcile(session, LATE)
    assert mailrun.confirm_item(session, o.run_id, o.item_ids["a"], LATE) == "confirmed"
    assert run_of(session, o.run_id).status == "done" and claim(session) == "sent"
    assert put(session, o, "a", "failed", LATE) == 0             # 舊執行緒醒來不覆蓋
    assert rows(session, o.run_id) == {"a": "confirmed"}
    assert mailrun.confirm_item(session, o.run_id, o.item_ids["a"], LATE) == "already"


def test_L10_confirm_uncertain_keeps_open_run(session):
    o = open_auto(session)
    send(session, o, Smtp(TimeoutError()))
    assert mailrun.confirm_item(session, o.run_id, o.item_ids["a"], NOW) == "confirmed"
    assert run_of(session, o.run_id).status == "aborted"         # 還有 pending，不轉 done
    assert claim(session) == "interrupted"                        # 認領照重算


@pytest.mark.parametrize("src", ["pending", "ok", "partial", "failed", "skip"])
def test_reject_confirm(session, src):
    o = open_auto(session, keys=("a",))
    session.execute(MailLog.__table__.update().values(status=src))
    session.commit()
    mailrun.reconcile(session, LATE)
    assert mailrun.confirm_item(session, o.run_id, o.item_ids["a"], LATE) == "refused"
    assert rows(session, o.run_id) == {"a": src}


def test_reject_confirm_while_sending_run(session):
    o = open_auto(session)
    start(session, o, "a")
    assert mailrun.confirm_item(session, o.run_id, o.item_ids["a"], NOW) == "refused"
    assert rows(session, o.run_id)["a"] == "sending"


def test_takeover_during_send_late_writeback_clears_flag(session, engine):
    """§6 第 22 項（走寄送迴圈）：末封寄送中被對帳接手，回寫成功 → 認領 sent。"""
    o = open_auto(session, keys=("a", "b"))

    def _taken_over():
        with Session(engine) as other:
            mailrun.reconcile(other, LATE)
            assert claim(other) == "interrupted"

    assert not send(session, o, Smtp(None, _taken_over), keys=("a", "b"), clock=lambda: NOW)
    assert rows(session, o.run_id) == {"a": "ok", "b": "ok"}
    assert run_of(session, o.run_id).status == "done" and claim(session) == "sent" and last_sent(session)


def test_reconcile_leaves_closed_runs(session):
    """aborted／done 不會被對帳改成別的狀態。"""
    a = open_auto(session, keys=("a",), rid="w43", week=LAST_WEEK)
    send(session, a, Smtp(TimeoutError()), keys=("a",))
    d = open_auto(session, keys=("a",))
    send(session, d, Smtp(), keys=("a",))
    assert mailrun.reconcile(session, LATE + dt.timedelta(days=1))["runs"] == []
    assert [run_of(session, x.run_id).status for x in (a, d)] == ["aborted", "done"]


def test_missing_mail_leaves_row_pending(session):
    o = open_auto(session, keys=("a",))
    with pytest.raises(KeyError):
        send(session, o, Smtp(), keys=())
    assert rows(session, o.run_id) == {"a": "pending"} and run_of(session, o.run_id).status == "aborted"


def test_claim_raw_reads_other_sessions_changes(session, engine):
    held = automail.try_claim(session, WEEK, "running", NOW)
    assert held and claim(session) == "running"
    with Session(engine) as other:
        assert automail._cas_claim(other, WEEK, "running|2026-10-26T08:00:00", "sent")
    assert claim(session) == "sent"


def test_finish_rejects_wrong_token(session):
    """輪還在 sending、但 owner_token 不是自己的：整個收尾放棄（含認領）。"""
    o = open_auto(session)
    before = run_of(session, o.run_id)
    assert not mailrun.finish_run(session, o.run_id, "別人", LATE, fail_pending=("smtp", "x"))
    assert run_of(session, o.run_id) == before and claim(session) == "running"
    assert set(rows(session, o.run_id).values()) == {"pending"}


def test_write_tx_refuses_dirty_session(session):
    session.add(MailLog(mode="send", status="ok", count=0))
    with pytest.raises(RuntimeError):
        open_auto(session)


def test_old_late_writeback_ignores_finished_newer_chain(session):
    """§6 第 22 項：新鏈已收尾（認領非 running），舊鏈回寫只改逐封狀態，不改認領。"""
    old = open_auto(session, keys=("a",))
    start(session, old, "a")
    mailrun.reconcile(session, LATE)
    new = open_auto(session, keys=("a",), rid="r2", now=LATE, may_claim=lambda raw: True)
    send(session, new, Smtp(smtplib.SMTPRecipientsRefused({})), keys=("a",), clock=lambda: LATE)
    assert claim(session) == "error"
    put(session, old, "a", "ok", LATE)
    assert rows(session, old.run_id) == {"a": "ok"} and claim(session) == "error" and last_sent(session) is None


def test_write_lock_is_taken_before_first_read(session, engine, fast_busy):
    """BEGIN IMMEDIATE：開輪交易一開始就持寫鎖，別人插不進來。"""
    seen = []

    def _check(_db):
        other = engine.raw_connection()
        try:
            other.cursor().execute("BEGIN IMMEDIATE")
            seen.append("搶到鎖")
            other.rollback()
        except Exception as e:  # noqa: BLE001
            seen.append(str(e))
        finally:
            other.close()

    open_auto(session, check=_check)
    assert seen == ["database is locked"]


# ── 本週中斷：漏寄清單與操作紀錄跟認領改動同一交易（審查 M1）──
def interrupted_records(db):
    missed = automail.get_state(db)["missed"]
    audits = db.execute(select(AuditLog.target).where(AuditLog.action == "auto_mail_interrupted")).scalars().all()
    return [m["week"] for m in missed], audits


def _stuck_run(db):
    o = open_auto(db)
    start(db, o, "a")
    put(db, o, "a", "ok")          # 有寄成一封，停住才算 interrupted


def _stuck_legacy(db):
    automail.try_claim(db, WEEK, "running", NOW)


@pytest.mark.parametrize("stuck", [_stuck_run, _stuck_legacy])
def test_reconcile_records_interrupted_without_caller(session, engine, stuck):
    """像催辦端點那樣只呼叫對帳、不看回傳值，漏寄清單與操作紀錄也要在。"""
    appsettings.set_json(session, automail.STATE_KEY, {"history": [{"week": LAST_WEEK}], "missed": []})
    stuck(session)
    mailrun.reconcile(session, LATE)
    mailrun.reconcile(session, LATE)                        # 再跑不重複記
    with Session(engine) as other:
        assert interrupted_records(other) == ([WEEK], ["week:" + WEEK])
        st = automail.get_state(other)
        assert st["history"] == [{"week": LAST_WEEK}]       # 其他內容不動
        m = st["missed"][0]
        assert m["scheduled"] == "2026-10-26T08:00" and m["detected_at"] == LATE.isoformat() and "中斷" in m["reason"]


def test_reconcile_no_record_for_other_week_or_error(session):
    old = open_auto(session, keys=("a", "b"), week=LAST_WEEK, now=NOW - dt.timedelta(days=7))
    start(session, old, "a", NOW - dt.timedelta(days=7))
    put(session, old, "a", "ok")
    mailrun.reconcile(session, LATE)
    assert claim(session, LAST_WEEK) == "interrupted" and interrupted_records(session) == ([], [])


@pytest.mark.parametrize("stuck", [_stuck_run, _stuck_legacy])
def test_reconcile_record_failure_rolls_back_everything(session, monkeypatch, stuck):
    stuck(session)
    before = automail._claim_raw(session, WEEK)

    def _boom(**kw):
        raise RuntimeError("寫不進操作紀錄")

    monkeypatch.setattr(mailrun, "AuditLog", _boom, raising=False)
    with pytest.raises(RuntimeError):
        mailrun.reconcile(session, LATE)
    assert automail._claim_raw(session, WEEK) == before and interrupted_records(session) == ([], [])
    assert all(r.status == "sending" for r in session.execute(select(MailRun.__table__)))


# ── 審查 M2 ──
def test_late_writeback_does_not_touch_running_claim(session):
    """最新鏈已被接手、本週認領又是 running（別人正在寄）→ 舊執行緒晚回寫不得改認領。"""
    o = open_auto(session, keys=("a",))
    start(session, o, "a")
    mailrun.reconcile(session, LATE)
    assert automail._cas_claim(session, WEEK, automail._claim_raw(session, WEEK), "running|2026-10-26T08:31:00")
    put(session, o, "a", "ok", LATE)
    assert rows(session, o.run_id) == {"a": "ok"}
    assert automail._claim_raw(session, WEEK) == "running|2026-10-26T08:31:00" and last_sent(session) is None


def test_before_send_refused_after_finish(session):
    """收尾後同一持有者不得再標 sending。"""
    o = open_auto(session, keys=("a", "b"))
    mailrun.finish_run(session, o.run_id, o.owner_token, NOW)
    assert run_of(session, o.run_id).owner_token == o.owner_token
    assert not mailrun.before_send(session, o.run_id, o.owner_token, o.item_ids["a"], LATE)
    assert rows(session, o.run_id) == {"a": "pending", "b": "pending"}
    assert run_of(session, o.run_id).heartbeat_at == NOW


# ── 人工確認的同交易掛點 ──
def test_confirm_hook_runs_in_same_transaction(session):
    o = open_auto(session, keys=("a",))
    send(session, o, Smtp(TimeoutError()), keys=("a",))

    def _boom(db):
        raise RuntimeError("操作紀錄寫不進去")

    with pytest.raises(RuntimeError):
        mailrun.confirm_item(session, o.run_id, o.item_ids["a"], NOW, on_confirm=_boom)
    assert rows(session, o.run_id) == {"a": "uncertain"} and claim(session) == "error"

    def _audit(db):
        db.add(AuditLog(username="su", action="mail_confirm"))

    assert mailrun.confirm_item(session, o.run_id, o.item_ids["a"], NOW, on_confirm=_audit) == "confirmed"
    assert mailrun.confirm_item(session, o.run_id, o.item_ids["a"], NOW, on_confirm=_boom) == "already"
    assert len(session.execute(select(AuditLog.id).where(AuditLog.action == "mail_confirm")).all()) == 1
