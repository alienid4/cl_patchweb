"""寄信輪次狀態機（P18 工作單 B）。設計：AI/P18_自動寄信健壯性_設計.md 2.2～2.5、2.12。

原則：寄之前先寫、寄之後補結果；沒寫成「寄送中」就不寄。所有狀態改變都是條件式更新（比對原狀態／
owner_token／認領完整原值），寫入交易一律 BEGIN IMMEDIATE。

逐封 mail_log.status：pending → sending → ok／partial／failed／uncertain；uncertain、sending 可人工改 confirmed。
輪 mail_run.status：sending → done／aborted／interrupted；aborted、interrupted 結清後可轉 done。

呼叫端：automail（排程、立即寄出、測試寄送）、mailer（手動催辦、週報，含命令列週報）。
對帳造成本週中斷時，漏寄清單與操作紀錄由 reconcile 自己寫；
告警由呼叫端處理（可由資料補建）。
"""
from __future__ import annotations

import datetime as dt
import json
import logging
import smtplib
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Callable, Iterable, Optional, Union

from sqlalchemy import select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from . import automail
from .db import safe_error
from .models import AppSetting, AuditLog, MailLog, MailRun

log = logging.getLogger("webvuln.mailrun")

LOCK_KEYS = {"auto": "auto", "reminders": "reminders", "weekly": "weekly", "test": None}
SENT_STATUSES = ("ok", "partial", "confirmed")          # 已寄
OPEN_STATUSES = ("pending", "sending", "uncertain")     # 未結清
INITIAL_STATUSES = ("pending", "skip", "failed")        # 開輪時可寫的狀態（L1、L2、L2b）
RESULT_STATUSES = ("ok", "partial", "failed", "uncertain")   # 寄後（L5～L8）
ERROR_KINDS = ("smtp", "config")
MISSED_KEEP = 30                                         # 同 automail._push_state 的上限
INTERRUPTED_REASON = "寄送中斷（程序中途停止），未自動重寄；請看發信紀錄確認後再決定是否手動寄出"


class OpenRefused(Exception):
    """開輪被擋：整筆交易已 rollback，沒有留下輪、逐封列或認領。"""


class DuplicateRequest(OpenRefused):
    def __init__(self, run_id: int):
        super().__init__("同一個 request_id 已開過輪")
        self.run_id = run_id


class LockHeld(OpenRefused):
    def __init__(self, run_id: int):
        super().__init__("同範圍的寄送正在進行")
        self.run_id = run_id


class ClaimTaken(OpenRefused):
    def __init__(self, raw: Optional[str]):
        super().__init__("本週認領不可取用")
        self.raw = raw


@dataclass(frozen=True)
class Item:
    """開輪時要寫的一列。status：pending（要寄）／skip（略過）／failed（開輪前組信失敗）。"""
    item_key: str
    status: str = "pending"
    owner: str = ""
    to: str = ""
    cc: str = ""
    mode: str = "send"
    count: int = 0
    error: Optional[str] = None


@dataclass(frozen=True)
class Mail:
    """組好的一封信。message 可給函式：在寄送時才組，組信格式錯只算這一封失敗。"""
    from_addr: str
    rcpts: list
    message: Union[str, Callable[[], str]]
    # 寄出前最後確認（W32-E）：回原因＝這封改記略過、不寄
    skip: Optional[Callable[[Session], Optional[str]]] = None


@dataclass(frozen=True)
class Result:
    """一封的寄送結果；寫不進資料庫時留在寄送執行緒的記憶體，下一次交易帶寫。"""
    item_id: int
    status: str
    error: Optional[str] = None


@dataclass
class OpenedRun:
    run_id: int
    owner_token: str
    item_ids: dict = field(default_factory=dict)   # item_key → mail_log.id
    pending: list = field(default_factory=list)    # 要寄的 item_key（照開輪順序）


# ── 已知但還沒寫進資料庫的寄後結果（只在本程序記憶體）──
# SMTP 已回覆、寫資料庫卻遇忙時，503 已經把這個結果告訴使用者；查詢要讀得到同一個數字，對帳時補寫。
# 以輪的 owner_token 分組。程序重啟或別的程序（命令列週報）查不到：那一封照「寄送中／不確定」顯示。
_UNSAVED: dict = {}


def unsaved(db: Session, run_id: int) -> dict:
    """{mail_log.id: Result}。只套在資料庫裡仍是 sending 的列。"""
    if not _UNSAVED:
        return {}
    token = db.execute(select(MailRun.owner_token).where(MailRun.id == run_id)).scalar()
    return dict(_UNSAVED.get(token) or {})


# ── 寫入交易 ──
@contextmanager
def write_tx(db: Session):
    """寫入交易：SQLite 明示 BEGIN IMMEDIATE，一開始就取寫鎖、吃滿 busy_timeout，不從讀快照升級。
    進來時 session 不得有未提交的改動（會先 rollback 結束讀取交易）。"""
    if db.new or db.dirty or db.deleted:
        raise RuntimeError("write_tx 進入前 session 有未提交的改動")
    db.rollback()
    try:
        if db.get_bind().dialect.name == "sqlite":
            db.connection().exec_driver_sql("BEGIN IMMEDIATE")
        yield
        db.commit()
    except BaseException:
        db.rollback()
        raise


# ── 認領結果（純函式）──
def best_states(rows: Iterable[tuple]) -> dict:
    """整條補寄鏈每個 item_key 的最佳狀態。rows＝(run_id, item_key, 逐封狀態, 該輪是否仍在 sending)。
    任一輪已寄 → sent；否則有 uncertain 或非進行中輪的 sending → uncertain；否則依最新一輪 failed／pending／skip
    （進行中輪的 sending 當 pending）。"""
    items: dict = {}
    for run_id, key, status, active in rows:
        items.setdefault(key, []).append((run_id, status, active))
    out = {}
    for key, seq in items.items():
        if any(s in SENT_STATUSES for _r, s, _a in seq):
            out[key] = "sent"
        elif any(s == "uncertain" or (s == "sending" and not a) for _r, s, a in seq):
            out[key] = "uncertain"
        else:
            last = max(seq, key=lambda x: x[0])[1]
            out[key] = "pending" if last == "sending" else last
    return out


def claim_result(rows: Iterable[tuple], error_kind: Optional[str], test_mode: bool) -> str:
    """設計 2.4 的表，由上往下第一個符合者。error_kind 取鏈上最新一輪的值。"""
    states = [s for s in best_states(rows).values() if s != "skip"]
    ok = "test" if test_mode else "sent"
    if not states:
        return ok
    sent, uncertain = states.count("sent"), states.count("uncertain")
    if not sent:
        return "retry" if not uncertain and error_kind in ERROR_KINDS else "error"
    if uncertain or "pending" in states:
        return "interrupted"
    return ok


# ── 內部（都要在 write_tx 裡呼叫）──
def _run_row(db: Session, run_id: int):
    return db.execute(select(MailRun.__table__).where(MailRun.id == run_id)).one_or_none()


def _is_open(db: Session, run_id: int) -> bool:
    return db.execute(select(MailLog.id).where(MailLog.run_id == run_id, MailLog.status.in_(OPEN_STATUSES))
                      .limit(1)).first() is not None


def _chain_claim(db: Session, root_id: int) -> str:
    rows = db.execute(select(MailRun.id, MailLog.item_key, MailLog.status, MailRun.status)
                      .join(MailLog, MailLog.run_id == MailRun.id).where(MailRun.root_run_id == root_id)).all()
    last = db.execute(select(MailRun.error_kind, MailRun.test_mode).where(MailRun.root_run_id == root_id)
                      .order_by(MailRun.id.desc()).limit(1)).one()
    return claim_result([(r, k, s, rs == "sending") for r, k, s, rs in rows], last.error_kind, last.test_mode)


def _write_last_sent(db: Session, now: dt.datetime) -> None:
    val = json.dumps(now.isoformat(timespec="seconds"), ensure_ascii=False)
    r = db.execute(update(AppSetting).where(AppSetting.key == automail.LAST_SENT_KEY).values(value=val))
    if not r.rowcount:
        db.add(AppSetting(key=automail.LAST_SENT_KEY, value=val))
        db.flush()


def _move_claim(db: Session, week: str, old_raw: str, status: str, now: dt.datetime) -> bool:
    """比對完整原值改認領；改成 sent 的同一交易寫最近正式寄送時間。"""
    new_raw = automail._stamp(status, now if status == "retry" else None)
    if not automail._cas_claim(db, week, old_raw, new_raw, commit=False):
        return False
    if status == "sent":
        _write_last_sent(db, now)
    return True


def _recompute_claim(db: Session, run, now: dt.datetime) -> None:
    """收尾之後才改到逐封結果（回寫、人工確認）：屬該週最新一條鏈、認領不是 running 時重算。"""
    if run.kind != "auto" or not run.week:
        return
    latest = db.execute(select(MailRun.root_run_id).where(MailRun.kind == "auto", MailRun.week == run.week)
                        .order_by(MailRun.id.desc()).limit(1)).scalar()
    if latest != run.root_run_id:
        return
    raw = automail._claim_raw(db, run.week)
    current = automail._claim_parts(raw)[0]
    if raw is None or current == "running":
        return
    status = _chain_claim(db, run.root_run_id)
    if status != current:
        _move_claim(db, run.week, raw, status, now)


def _after_change(db: Session, run_id: int, now: dt.datetime) -> None:
    """輪已不在 sending 時逐封結果有變（L5～L10）：結清就轉 done（R6、R7），並重算認領。"""
    run = _run_row(db, run_id)
    if run is None or run.status == "sending":
        return
    if run.status in ("aborted", "interrupted") and not _is_open(db, run_id):
        db.execute(update(MailRun).where(MailRun.id == run_id, MailRun.status == run.status).values(status="done"))
    _recompute_claim(db, run, now)


def _apply_results(db: Session, run_id: int, results: Iterable[Result], now: dt.datetime) -> int:
    """寄後結果：只有仍是 sending 的列能改（寄它的執行緒即使已被接手也可回寫）。回改到的列數。"""
    n = 0
    for res in results:
        if res.status not in RESULT_STATUSES:
            raise ValueError("不允許的寄送結果：%s" % res.status)
        r = db.execute(update(MailLog).where(MailLog.id == res.item_id, MailLog.run_id == run_id,
                                             MailLog.status == "sending")
                       .values(status=res.status, error=res.error))
        n += r.rowcount or 0
    if n:
        _after_change(db, run_id, now)
    return n


# ── 開輪（R1；L1、L2、L2b）──
def open_run(db: Session, *, kind: str, items: list, request_id: str, trigger: str, by_user: str,
             now: dt.datetime, test_mode: bool = False, week: Optional[str] = None,
             scope_dept: Optional[str] = None, scope_params: Optional[dict] = None,
             parent_run_id: Optional[int] = None, root_run_id: Optional[int] = None,
             check: Optional[Callable[[Session], None]] = None,
             may_claim: Optional[Callable[[str], bool]] = None, sender: Optional[str] = None) -> OpenedRun:
    """單一交易：request_id 查重 → 鎖與 running 認領 → check → 認領 CAS（僅 auto）→ 插 mail_run 與全部 mail_log。

    check(db)：在寫鎖內做呼叫端的檢查（例 expected_last_run_id），要擋就丟例外，不得 commit。
    may_claim(目前認領完整值)：本週已有認領列時，回 True 才接手（不給＝不接手）。running 一律不可取。
    sender：逐封紀錄的寄送者，不給＝by_user。"""
    if kind not in LOCK_KEYS:
        raise ValueError("不認得的類別：%s" % kind)
    if kind == "auto" and not week:
        raise ValueError("自動寄信要給週次")
    bad = [i.status for i in items if i.status not in INITIAL_STATUSES]
    if bad:
        raise ValueError("開輪不允許的逐封狀態：%s" % bad[0])
    lock_key = LOCK_KEYS[kind]
    token = uuid.uuid4().hex
    with write_tx(db):
        dup = db.execute(select(MailRun.id).where(MailRun.request_id == request_id)).scalar()
        if dup is not None:
            raise DuplicateRequest(dup)
        if lock_key:
            held = db.execute(select(MailRun.id).where(MailRun.lock_key == lock_key)).scalar()
            if held is not None:
                raise LockHeld(held)
        old = automail._claim_raw(db, week) if kind == "auto" else None
        if automail._claim_parts(old)[0] == "running":
            raise ClaimTaken(old)
        if check is not None:
            check(db)
        claim_raw = None
        if kind == "auto":
            if old is not None and not (may_claim and may_claim(old)):
                raise ClaimTaken(old)
            claim_raw = automail._stamp("running", now)
            taken = (automail.try_claim(db, week, "running", now, commit=False) if old is None
                     else automail._cas_claim(db, week, old, claim_raw, commit=False))
            if not taken:
                raise ClaimTaken(old)
        run = MailRun(kind=kind, week=week, lock_key=lock_key, request_id=request_id, owner_token=token,
                      claim_raw=claim_raw, heartbeat_at=now, status="sending", parent_run_id=parent_run_id,
                      root_run_id=root_run_id, scope_dept=scope_dept, scope_params=scope_params, trigger=trigger,
                      by_user=(by_user or "")[:100], test_mode=test_mode, created_at=now)
        db.add(run)
        db.flush()
        if run.root_run_id is None:
            run.root_run_id = run.id
        logs = [MailLog(run_id=run.id, item_key=i.item_key, status=i.status, sent_at=now,
                        sender=(sender or by_user or "")[:100], owner=i.owner[:100], to=i.to[:300], cc=i.cc[:500],
                        mode=i.mode, count=i.count, error=i.error) for i in items]
        db.add_all(logs)
        db.flush()
        opened = OpenedRun(run_id=run.id, owner_token=token,
                           item_ids={r.item_key: r.id for r in logs},
                           pending=[r.item_key for r in logs if r.status == "pending"])
    return opened


# ── 寄前（L3）、寄後（L5～L8）──
def before_send(db: Session, run_id: int, owner_token: str, item_id: int, now: dt.datetime,
                carried: Iterable[Result] = (), skip: Optional[Callable] = None):
    """心跳＋pending → sending，順手帶寫前面沒寫成的結果。回 False＝不可寄（已被接手或列不是 pending）；
    帶寫的結果仍會提交。資料庫寫不進去往外拋（呼叫端不得寄這封）。
    skip：在同一個寫入交易裡再確認收件人；回原因就把這列記成略過，本函式回那個原因。"""
    with write_tx(db):
        _apply_results(db, run_id, carried, now)
        beat = db.execute(update(MailRun).where(MailRun.id == run_id, MailRun.owner_token == owner_token,
                                                MailRun.status == "sending").values(heartbeat_at=now))
        if beat.rowcount != 1:
            return False
        why = None
        if skip is not None:
            db.expire_all()
            why = skip(db)
        r = db.execute(update(MailLog).where(MailLog.id == item_id, MailLog.run_id == run_id,
                                             MailLog.status == "pending")
                       .values(**({"status": "skip", "error": why} if why else
                                  {"status": "sending", "attempted_at": now})))
        if why and r.rowcount == 1:
            return why
        return r.rowcount == 1


def write_results(db: Session, run_id: int, results: Iterable[Result], now: dt.datetime) -> int:
    with write_tx(db):
        return _apply_results(db, run_id, results, now)


# ── 收尾（R2、R3；L4）──
def finish_run(db: Session, run_id: int, owner_token: str, now: dt.datetime, carried: Iterable[Result] = (),
               fail_pending: Optional[tuple] = None) -> bool:
    """單一交易收尾。fail_pending＝(error_kind, 錯誤文字)：全部 pending 改 failed。
    回 False＝這一輪已不是自己的（整個收尾放棄，含認領）；帶寫的寄後結果照寫。"""
    if fail_pending and fail_pending[0] not in ERROR_KINDS:
        raise ValueError("不認得的 error_kind：%s" % fail_pending[0])
    with write_tx(db):
        _apply_results(db, run_id, carried, now)
        mine = db.execute(update(MailRun).where(MailRun.id == run_id, MailRun.owner_token == owner_token,
                                                MailRun.status == "sending").values(heartbeat_at=now))
        if mine.rowcount != 1:
            return False
        if fail_pending:
            db.execute(update(MailLog).where(MailLog.run_id == run_id, MailLog.status == "pending")
                       .values(status="failed", error=fail_pending[1]))
            db.execute(update(MailRun).where(MailRun.id == run_id).values(error_kind=fail_pending[0]))
        run = _run_row(db, run_id)
        status = "aborted" if run.error_kind or _is_open(db, run_id) else "done"
        db.execute(update(MailRun).where(MailRun.id == run_id)
                   .values(status=status, lock_key=None, finished_at=now))
        if run.kind == "auto" and run.claim_raw:
            _move_claim(db, run.week, run.claim_raw, _chain_claim(db, run.root_run_id), now)
    return True


# ── 人工確認（L9、L10；端點在第二段）──
def confirm_item(db: Session, run_id: int, item_id: int, now: dt.datetime,
                 on_confirm: Optional[Callable[[Session], None]] = None) -> str:
    """回 confirmed／already／refused。輪仍在 sending 時一律 refused（停滯的輪呼叫端要先對帳）。

    on_confirm(db)：只在這次真的改成 confirmed 時、於同一交易內呼叫（寫操作紀錄用），不得 commit；
    丟例外則整筆不成立。"""
    with write_tx(db):
        run = _run_row(db, run_id)
        if run is None or run.status == "sending":
            return "refused"
        r = db.execute(update(MailLog).where(MailLog.id == item_id, MailLog.run_id == run_id,
                                             MailLog.status.in_(("uncertain", "sending")))
                       .values(status="confirmed"))
        if r.rowcount != 1:
            now_status = db.execute(select(MailLog.status).where(MailLog.id == item_id,
                                                                 MailLog.run_id == run_id)).scalar()
            return "already" if now_status == "confirmed" else "refused"
        _after_change(db, run_id, now)
        if on_confirm is not None:
            on_confirm(db)
    return "confirmed"


# ── 對帳（R4、R5；認領兜底）──
def _stale(at: Optional[dt.datetime], now: dt.datetime) -> bool:
    return at is not None and now - at > automail.STALE_RUNNING


def _running_claims(db: Session) -> list:
    """[(週, 認領完整值)]，只回狀態是 running 的。"""
    prefix = automail.CLAIM_PREFIX
    keys = db.execute(select(AppSetting.key).where(AppSetting.key.startswith(prefix, autoescape=True))).scalars()
    out = []
    for key in list(keys):
        week = key[len(prefix):]
        raw = automail._claim_raw(db, week)
        if automail._claim_parts(raw)[0] == "running":
            out.append((week, raw))
    return out


def _run_of_claim(db: Session, week: str, raw: str):
    return db.execute(select(MailRun.__table__).where(MailRun.kind == "auto", MailRun.week == week,
                                                      MailRun.claim_raw == raw)
                      .order_by(MailRun.id.desc()).limit(1)).one_or_none()


def _scan(db: Session, now: dt.datetime) -> tuple:
    """回 (停滯的 sending 輪, 已終態但認領仍 running 的 (週, 值, 輪), 本週超時的舊版認領值或 None)。"""
    stale = db.execute(select(MailRun.__table__).where(
        MailRun.status == "sending", MailRun.heartbeat_at < now - automail.STALE_RUNNING)
        .order_by(MailRun.id)).all()
    this_week = automail.iso_week(now.date())
    orphans, legacy = [], None
    for week, raw in _running_claims(db):
        run = _run_of_claim(db, week, raw)
        if run is not None:
            if run.status != "sending":
                orphans.append((week, raw, run))
        elif week == this_week and _stale(automail._claim_parts(raw)[1], now):
            legacy = raw
    return stale, orphans, legacy


def _record_interrupted(db: Session, week: str, now: dt.datetime) -> None:
    """本週認領被對帳改成 interrupted：同一交易寫漏寄清單與操作紀錄。呼叫端漏接回傳值也不會漏記
    （認領一改掉，之後的對帳就看不到這件事了）。不用 automail._push_state／security.log_audit：它們自己 commit。"""
    cfg = automail.get_settings(db)
    missed = {"week": week, "scheduled": automail._sched_dt(cfg, now).isoformat(timespec="minutes"),
              "detected_at": now.isoformat(timespec="seconds"), "reason": INTERRUPTED_REASON}
    where = AppSetting.key == automail.STATE_KEY
    value = db.execute(select(AppSetting.value).where(where)).scalar()   # 只取欄位值，不吃 ORM 快取
    try:
        state = json.loads(value) if value else {}
    except ValueError:
        state = {}
    if not isinstance(state, dict):
        state = {}
    state["missed"] = ([missed] + list(state.get("missed") or []))[:MISSED_KEEP]
    new = json.dumps(state, ensure_ascii=False)
    if not db.execute(update(AppSetting).where(where).values(value=new)).rowcount:
        db.add(AppSetting(key=automail.STATE_KEY, value=new))
    db.add(AuditLog(username=automail.SCHED_USER, action="auto_mail_interrupted", target="week:" + week,
                    detail="排程 %s：%s" % (missed["scheduled"], missed["reason"])))
    db.flush()


def reconcile(db: Session, now: dt.datetime) -> dict:
    """對帳：掃所有類別、所有週的停滯輪與沒收掉的認領；心跳新鮮的輪不碰。沒事做就不取寫鎖。

    回 {"runs": [(run_id, 新狀態)], "legacy": 有無走舊版認領兜底, "week_interrupted": 本週認領是否被改成
    interrupted, "week_run_id": 造成它的輪（舊版認領為 None）}。
    week_interrupted 為 True 時，漏寄清單與操作紀錄已在同一交易寫好（呼叫端不要再寫），只剩告警由呼叫端處理。"""
    out = {"runs": [], "legacy": False, "week_interrupted": False, "week_run_id": None}
    if not any(_scan(db, now)):
        return out
    this_week = automail.iso_week(now.date())

    def _claim_moved(run, raw):
        status = _chain_claim(db, run.root_run_id)
        if _move_claim(db, run.week, raw, status, now) and status == "interrupted" and run.week == this_week:
            out["week_interrupted"], out["week_run_id"] = True, run.id

    taken = []
    with write_tx(db):
        stale, orphans, legacy = _scan(db, now)
        for run in stale:
            _apply_results(db, run.id, list(_UNSAVED.get(run.owner_token, {}).values()), now)   # 先補寫再判結清
            status = "interrupted" if _is_open(db, run.id) else "done"
            took = db.execute(update(MailRun).where(
                MailRun.id == run.id, MailRun.status == "sending", MailRun.owner_token == run.owner_token,
                MailRun.heartbeat_at == run.heartbeat_at)
                .values(status=status, lock_key=None, owner_token=None, finished_at=now))
            if took.rowcount != 1:
                continue
            out["runs"].append((run.id, status))
            taken.append(run.owner_token)
            if run.kind == "auto" and run.claim_raw and automail._claim_raw(db, run.week) == run.claim_raw:
                _claim_moved(run, run.claim_raw)
        for _week, raw, run in orphans:
            _claim_moved(run, raw)
        if legacy and automail._cas_claim(db, this_week, legacy, "interrupted", commit=False):
            out["legacy"] = out["week_interrupted"] = True
        if out["week_interrupted"]:
            _record_interrupted(db, this_week, now)
    for token in taken:   # 交易提交了才丟
        _UNSAVED.pop(token, None)
    return out


# ── 寄送迴圈（四條寄信路徑共用）──
_REJECTED = (smtplib.SMTPRecipientsRefused, smtplib.SMTPSenderRefused, smtplib.SMTPDataError)


def _alive(srv) -> bool:
    """主機回 421 斷線後 sock 仍可能非空，要主動探測。"""
    try:
        return srv.noop()[0] == 250
    except Exception:  # noqa: BLE001
        return False


def _send_one(srv, item_id: int, mail: Mail) -> Result:
    try:
        msg = mail.message() if callable(mail.message) else mail.message
        refused = srv.sendmail(mail.from_addr, mail.rcpts, msg)
    except _REJECTED as e:   # 要排在 OSError 前面：SMTPException 是 OSError 的子類
        return Result(item_id, "failed", str(e)[:200])
    except OSError as e:     # 斷線、逾時、其他網路錯誤：主機可能已收信
        return Result(item_id, "uncertain", str(e)[:200])
    except Exception as e:  # noqa: BLE001 - 組信格式錯
        return Result(item_id, "failed", str(e)[:200])
    if refused:
        return Result(item_id, "partial", automail.refused_text(refused))
    return Result(item_id, "ok")


def send_run(db: Session, opened: OpenedRun, mails: dict, connect: Optional[Callable], *,
             clock: Callable[[], dt.datetime] = dt.datetime.now, config_error: Optional[str] = None,
             on_send_start: Optional[Callable[[], None]] = None, progress: Optional[dict] = None) -> bool:
    """寄出 opened 的全部 pending 列並收尾。mails＝{item_key: Mail}（開寄前組好）；connect() 回 SMTP 連線。

    on_send_start：第一次 sendmail 之前呼叫一次。progress：記憶體筆數（sent／failed／uncertain／pending），
    供遇忙訊息用。回 finish_run 的結果；收尾寫不進去往外拋 OperationalError。"""
    progress = {} if progress is None else progress

    def _finish(*args, **kw) -> bool:
        done = finish_run(db, opened.run_id, opened.owner_token, clock(), *args, **kw)
        _UNSAVED.pop(opened.owner_token, None)   # 收尾交易提交了，帶寫的結果都在資料庫
        return done

    progress.update(sent=0, failed=0, uncertain=0, pending=len(opened.pending))
    carried: list = []
    if not opened.pending:
        return _finish()
    if config_error:
        return _finish(fail_pending=("config", config_error))
    try:
        srv = connect()
    except Exception as e:  # noqa: BLE001
        return _finish(fail_pending=("smtp", "連不到 SMTP 主機：%s" % str(e)[:200]))
    broken = started = False
    try:
        try:
            for key in opened.pending:
                item_id, mail = opened.item_ids[key], mails[key]   # 缺信件要在標 sending 之前就炸
                if not _alive(srv):
                    broken = True
                    break
                try:
                    ready = before_send(db, opened.run_id, opened.owner_token, item_id, clock(), carried, mail.skip)
                    if not ready:
                        carried = []   # 回 False 時帶寫的結果已提交
                        break
                except SQLAlchemyError as e:
                    log.warning("寄前寫入失敗，停止本輪（run %s）：%s", opened.run_id, safe_error(e))
                    break
                carried = []
                if ready is not True:   # 寄出前發現收件人不能收了：已記略過
                    progress["pending"] -= 1
                    continue
                if not started:
                    started = True
                    if on_send_start:
                        on_send_start()
                res = _send_one(srv, item_id, mail)
                _UNSAVED.setdefault(opened.owner_token, {})[item_id] = res
                progress["pending"] -= 1
                progress["sent" if res.status in SENT_STATUSES else res.status] += 1
                try:
                    write_results(db, opened.run_id, [res], clock())
                except SQLAlchemyError as e:
                    log.warning("寄後寫入失敗，下一次交易帶寫（run %s）：%s", opened.run_id, safe_error(e))
                    carried.append(res)
                if res.status == "uncertain":
                    broken = True
                    break
        except Exception:
            try:   # 未預期的例外：盡力收尾，例外照舊往外丟
                _finish(carried)
            except Exception as e:  # noqa: BLE001 - 收不掉就交給對帳
                log.error("盡力收尾失敗（run %s）：%s", opened.run_id, safe_error(e))
            raise
        return _finish(carried)
    finally:
        try:
            (getattr(srv, "close", None) or srv.quit)() if broken else srv.quit()
        except Exception:  # noqa: BLE001
            pass
