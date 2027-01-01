"""每週部門週報排程進入點（#8）。由 cron／systemd timer 每週一 08:00 呼叫：

    python -m webvuln.weekly

寄給「有開啟每週報告(weekly_report)且有信箱」的部門窗口(dept_admin)，各寄自己部門的週報
（內含直達連結，點開可列印／存 PDF）。寄件人用系統預設寄件人 from_default（自動寄送無操作者）。
離開碼：0＝全部完成；1＝有失敗、寄送未完成、或寄過之後遇忙；2＝沒寄（設定不足、另一批寄送中、開寄前遇忙）。
失敗或未設定時印訊息並以非 0 離開，方便 cron 記錄。
"""
from __future__ import annotations

import sys

from sqlalchemy.exc import OperationalError

from .db import SessionLocal, init_db, is_busy
from . import appsettings, automail, mailer

STATUS_TEXT = {"ok": "已寄", "partial": "部分收件人被拒", "failed": "失敗", "skip": "略過", "pending": "未寄",
               "uncertain": "不確定", "confirmed": "人工確認已寄達"}


def _busy_message(opened: bool, started: bool, progress: dict) -> str:
    if started:
        return "%s（已寄 %d、未寄 %d、不確定 %d）" % (
            mailer.MAIL_BUSY_SENT, progress.get("sent", 0), progress.get("pending", 0) + progress.get("failed", 0),
            progress.get("uncertain", 0))
    return mailer.MAIL_BUSY_LOCKED if opened else mailer.MAIL_BUSY_BEFORE


def main() -> int:
    seen = {"opened": False, "started": False}
    hooks = automail.SendHooks(on_opened=lambda _run_id: seen.update(opened=True),
                               on_send_start=lambda: seen.update(started=True))
    db = None
    try:
        init_db()
        db = SessionLocal()
        cfg = appsettings.get_email_config(db)
        summary = mailer.send_weekly(db, cfg, hooks=hooks, trigger="cli")
    except automail.RunRefused as e:
        print("[weekly] 未執行：%s" % e)
        return 2
    except ValueError as e:
        print("[weekly] 未執行：%s" % e)
        return 2
    except OperationalError as e:
        if not is_busy(e):
            raise
        print("[weekly] " + _busy_message(seen["opened"], seen["started"], hooks.progress))
        return 1 if seen["started"] else 2
    finally:
        if db is not None:
            db.close()
    print("[weekly] 寄出 %d　略過 %d　失敗 %d　部分被拒 %d　未寄 %d　不確定 %d" % (
        summary["sent"], summary["skipped"], summary["failed"], summary["partial"], summary["pending"],
        summary["uncertain"]))
    for d in summary["details"]:
        status = d.get("status")
        print("  - %s → %s %s%s" % (d.get("owner"), d.get("to") or "(無)", STATUS_TEXT.get(status, "不確定"),
                                    ("：" + d["error"]) if d.get("error") else ""))
    return 1 if summary["failed"] or summary["partial"] or summary["incomplete"] else 0


if __name__ == "__main__":
    sys.exit(main())
