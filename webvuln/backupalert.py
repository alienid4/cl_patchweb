"""備份卡住的通知（P15-A）：畫面告警條＋寄信，走既有的自動寄信告警機制。

狀態存在 app_setting（key=backup_stall_alert）。卡住的常常就是系統自己的資料庫，當下可能寫不進去，
所以事件先放記憶體（畫面照樣看得到），背景寫入；寫不進去就留著，排程每分鐘補寫、補寄。
服務重啟會丟掉還沒寫進去的事件（log 仍有）。
"""
from __future__ import annotations

import datetime as dt
import logging
import threading
from typing import Optional

from sqlalchemy.orm import Session

from . import appsettings, automail
from .db import safe_error

log = logging.getLogger("webvuln.backupalert")

KEY = "backup_stall_alert"
WHERE = {"delete_batch": "刪除匯入批次", "case_restore": "承辦狀態還原", "rowkey": "開機資料轉換"}

_PENDING: list[dict] = []
_THREADS: list[threading.Thread] = []
_LOCK = threading.Lock()


def report(bind, where: str, seconds, now: Optional[dt.datetime] = None) -> None:
    """記一次卡住並在背景通知。不丟例外、不等寄信。"""
    try:
        _PENDING.append({"where": where, "seconds": seconds,
                         "at": (now or dt.datetime.now()).isoformat(timespec="seconds")})
        t = threading.Thread(target=_run, args=(bind,), daemon=True, name="backup-alert")
        _THREADS.append(t)
        t.start()
    except Exception as e:  # noqa: BLE001
        log.error("backup alert failed：%s", safe_error(e))


def wait() -> None:
    """等背景通知做完（測試用）。"""
    while _THREADS:
        _THREADS.pop().join(60)


def _run(bind) -> None:
    try:
        with Session(bind=bind, autoflush=False, expire_on_commit=False) as db:
            flush(db)
    except Exception as e:  # noqa: BLE001
        log.error("backup alert failed：%s", safe_error(e))


def flush(db: Session) -> None:
    """把還沒寫進資料庫的事件寫入（需要通知的就建告警並試寄）。寫不進去留到下次。"""
    with _LOCK:
        while _PENDING:
            try:
                _record(db, _PENDING[0])
            except Exception as e:  # noqa: BLE001
                db.rollback()
                log.warning("備份卡住告警暫時寫不進資料庫，稍後再試：%s", safe_error(e))
                return
            _PENDING.pop(0)


def _repeat(db: Session) -> dt.timedelta:
    return dt.timedelta(hours=appsettings.get_general_config(db)["backup_alert_repeat_hours"])


def _state(db: Session) -> dict:
    st = appsettings.get_json(db, KEY, {})
    return st if isinstance(st, dict) else {}


def _record(db: Session, ev: dict) -> None:
    at = dt.datetime.fromisoformat(ev["at"])
    st = _state(db)
    alerted = st.get("alerted_at")
    if not alerted or at - dt.datetime.fromisoformat(alerted) >= _repeat(db):
        week = automail.iso_week(at.date())
        key = "backup_stall:" + ev["at"]
        name = WHERE.get(ev["where"], ev["where"])
        body = "\n".join([
            "%s 資料庫備份連續 %g 秒沒有進度，已中斷（%s）。" % (ev["at"].replace("T", " "), ev["seconds"], name),
            "因為沒有備份，這次沒有動任何資料。" + (
                "服務照常啟動，下次重開服務會再試一次資料轉換。" if ev["where"] == "rowkey" else "請稍後再操作一次。"),
            "", "常見原因：有別的程式開著資料庫並鎖住它，請到伺服器確認。",
            "（同一原因 %d 小時內只寄一次；本信由弱點彙總系統自動發送）" % (_repeat(db).total_seconds() // 3600)])
        automail.raise_alert(db, automail.get_settings(db), week, key,
                             "【告警】弱點系統資料庫備份卡住（%s沒有執行）" % name, body, at, fallback_super=True)
        if automail._load_alert(db, automail._alert_key(week, key))[1] is None:
            raise RuntimeError("告警事件沒有寫入")   # raise_alert 自己吞掉寫入錯誤
        st["alerted_at"] = ev["at"]
    st.update(at=ev["at"], where=ev["where"], seconds=ev["seconds"])
    appsettings.set_json(db, KEY, st)


def banner(db: Session, now: dt.datetime) -> list[dict]:
    """給 Super Admin 紅色橫幅：最近一次卡住在告警間隔內就顯示（唯讀，不寄信）。"""
    events = list(_PENDING)
    window = dt.timedelta(hours=24)
    try:
        window = _repeat(db)
        st = _state(db)
        if st.get("at"):
            events.append(st)
    except Exception as e:  # noqa: BLE001 - 橫幅失敗不擋畫面
        db.rollback()
        log.error("backup alert banner failed：%s", safe_error(e))
    if not events:
        return []
    ev = max(events, key=lambda x: x["at"])
    at = dt.datetime.fromisoformat(ev["at"])
    if now - at >= window:
        return []
    return [{"level": "error", "week": automail.iso_week(at.date()),
             "text": "備份卡住（%s）：%s 資料庫備份連續 %g 秒沒有進度已中斷，沒有動資料%s。請確認是否有其他程式鎖住資料庫。" % (
                 WHERE.get(ev["where"], ev["where"]), at.strftime("%m/%d %H:%M"), ev["seconds"],
                 "，下次重開服務再試" if ev["where"] == "rowkey" else "")}]
