#!/usr/bin/env python3
"""寄信紀錄唯讀檢查（P18 設計 6-23、第 7 節第 11 項）。上線後、演練後用來回頭確認寄送紀錄自洽。

只讀：資料庫一律用唯讀 URI（mode=ro）開啟，不寫任何表、不建任何檔案內容。
輸出只有輪次編號、類別、狀態與筆數，不印姓名、信箱、員編。

檢查項目（任一不過，離開碼 1）：
  1. done 輪沒有 pending、sending、uncertain 的逐封列；
  2. 非 sending 輪的 lock_key 都是空的；
  3. 每輪筆數加總等於逐封紀錄：逐封狀態都認得、沒有找不到輪的逐封列、
     執行紀錄（auto_mail_state）記的已寄＋失敗＋部分被拒＋略過＋未寄＋不確定等於該輪逐封列數（各類不重複）；
  4. 沒有停滯超過門檻（預設 30 分）仍是 sending 的輪（逐一列出）。
aborted、interrupted 輪殘留的 sending 是預期現象（算不確定），只列出、不算錯。
給了 --smtp-log（假 SMTP 的收件紀錄，一行一封 {"rcpts":[...]}）時，另驗每一列 ok 的收件人都收得到。

用法：python3 ops/check_mail_runs.py --db <vuln.db> [--stale-minutes 30] [--smtp-log <檔>]
離開碼：0＝全部通過；1＝有問題；2＝打不開資料庫或缺寄送紀錄的表。
"""
from __future__ import annotations

import argparse
import collections
import datetime as dt
import json
import sqlite3
import sys
from pathlib import Path

KNOWN = ("pending", "sending", "ok", "partial", "failed", "skip", "uncertain", "confirmed")
OPEN = ("pending", "sending", "uncertain")
RECORD_KEYS = ("sent", "failed", "skipped", "pending", "uncertain")


def open_ro(path: Path) -> sqlite3.Connection:
    """唯讀開庫：檔案不存在就失敗，不會順手建一個空的。"""
    con = sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True, timeout=10)
    con.execute("BEGIN")   # 整份檢查看同一個快照
    return con


def _records(con: sqlite3.Connection) -> list:
    """執行紀錄裡帶 run_id 的每一筆（last_run 與 history）。沒有 app_setting 表或內容壞掉就回空。"""
    try:
        row = con.execute("select value from app_setting where key='auto_mail_state'").fetchone()
        state = json.loads(row[0]) if row and row[0] else {}
    except (sqlite3.OperationalError, ValueError):
        return []
    recs = list(state.get("history") or []) + [state.get("last_run")]
    return [r for r in recs if isinstance(r, dict) and r.get("run_id")]


def check(con: sqlite3.Connection, now: dt.datetime, stale_minutes: int = 30, smtp_log: list = None) -> tuple:
    """回 (問題清單, 提示清單, 摘要)。"""
    problems, notes = [], []
    runs = {r[0]: {"kind": r[1], "status": r[2], "lock_key": r[3], "heartbeat": r[4]} for r in con.execute(
        "select id, kind, status, lock_key, heartbeat_at from mail_run")}
    items = collections.defaultdict(collections.Counter)
    for run_id, status, n in con.execute(
            "select run_id, status, count(*) from mail_log where run_id is not null group by run_id, status"):
        items[run_id][status] += n

    for run_id in sorted(items):
        if run_id not in runs:
            problems.append("逐封紀錄指到不存在的輪 %s（%d 列）" % (run_id, sum(items[run_id].values())))

    for run_id, run in sorted(runs.items()):
        tag = "輪 %s（%s，%s）" % (run_id, run["kind"], run["status"])
        c = items.get(run_id, collections.Counter())
        unknown = sum(n for s, n in c.items() if s not in KNOWN)
        if unknown:
            problems.append("%s 有 %d 列認不得的逐封狀態，筆數加總對不上" % (tag, unknown))
        left = {s: c[s] for s in OPEN if c[s]}
        if run["status"] == "done" and left:
            problems.append("%s 已完成卻有未結清的列 %s" % (tag, left))
        if run["status"] != "sending" and run["lock_key"] is not None:
            problems.append("%s 已不在寄送中，lock_key 卻不是空的" % tag)
        if run["status"] in ("aborted", "interrupted") and c["sending"]:
            notes.append("%s 有 %d 列停在寄送中（算不確定，預期殘留）" % (tag, c["sending"]))
        if run["status"] == "sending":
            beat = dt.datetime.fromisoformat(run["heartbeat"])
            idle = now - beat
            if idle > dt.timedelta(minutes=stale_minutes):
                problems.append("%s 停滯超過 %d 分（最後動靜 %s）" % (
                    tag, stale_minutes, beat.isoformat(sep=" ", timespec="seconds")))
            else:
                notes.append("%s 寄送中" % tag)

    seen = set()
    for rec in _records(con):
        run_id = rec["run_id"]
        if run_id in seen or not all(isinstance(rec.get(k), int) for k in RECORD_KEYS):
            continue
        seen.add(run_id)
        total = sum(rec[k] for k in RECORD_KEYS) + int(rec.get("partial") or 0)
        rows = sum(items.get(run_id, {}).values())
        if total != rows:
            problems.append("輪 %s 執行紀錄的筆數加總 %d，逐封紀錄 %d 列" % (run_id, total, rows))

    if smtp_log is not None:
        got = collections.Counter(a.lower() for m in smtp_log for a in m.get("rcpts") or [])
        want = collections.Counter()
        for (to,) in con.execute("select \"to\" from mail_log where run_id is not null and status='ok'"):
            want.update(a.strip().lower() for a in (to or "").split(",") if a.strip())
        short = sum(n - got[a] for a, n in want.items() if n > got[a])
        if short:
            problems.append("有 %d 個 ok 列的收件人在郵件主機收件紀錄裡找不到" % short)

    total = collections.Counter()
    for c in items.values():
        total.update(c)
    summary = {"runs": len(runs), "by_status": dict(collections.Counter(r["status"] for r in runs.values())),
               "items": dict(total), "records_compared": len(seen)}
    return problems, notes, summary


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="寄信紀錄唯讀檢查")
    ap.add_argument("--db", required=True, help="vuln.db 路徑")
    ap.add_argument("--stale-minutes", type=int, default=30, help="停滯門檻（分），預設 30")
    ap.add_argument("--smtp-log", help="假 SMTP 收件紀錄（演練用）")
    a = ap.parse_args(argv)
    try:
        smtp_log = None
        if a.smtp_log:
            smtp_log = [json.loads(x) for x in Path(a.smtp_log).read_text(encoding="utf-8").splitlines() if x.strip()]
        con = open_ro(Path(a.db))
        try:
            problems, notes, summary = check(con, dt.datetime.now(), a.stale_minutes, smtp_log)
        finally:
            con.close()
    except (sqlite3.Error, OSError, ValueError) as e:
        print("[FAIL] 無法檢查：%s：%s" % (type(e).__name__, e))
        return 2
    print("輪數 %d %s；逐封列 %s；比對過執行紀錄 %d 輪" % (
        summary["runs"], summary["by_status"], summary["items"], summary["records_compared"]))
    for n in notes:
        print("[提示] " + n)
    for p in problems:
        print("[FAIL] " + p)
    print("[PASS] 寄送紀錄檢查通過" if not problems else "[FAIL] 共 %d 個問題" % len(problems))
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
