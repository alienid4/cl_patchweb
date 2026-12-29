#!/usr/bin/env python3
"""W26 轉單演練：拿資料庫的複本，走一次 升版 → 轉 20 筆 → 驗看得到／統計／催辦預覽 → 收回 → 重新匯入後再查。

只讀來源資料庫（線上備份），所有改動都在工作目錄的複本上；附件目錄是空的新目錄；
複本裡的寄信與 AD 登入先關掉、自動寄信執行緒不啟動，不會寄任何信。
輸出只有筆數與 PASS／FAIL，不印姓名、主機、密碼（演練帳號的密碼每次隨機產生、不落地）。

用法（在放新版程式的 APP 目錄下）：
  python3 ops/rehearse_w26.py --src <來源 vuln.db> --work <全新的工作目錄> --port <空的埠>
"""
from __future__ import annotations

import argparse
import datetime as dt
import http.cookiejar
import json
import os
import secrets
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

APP = Path(__file__).resolve().parents[1]
FAILS: list = []
N = 20


def check(name: str, ok: bool, detail="") -> None:
    print("[%s] %s %s" % ("PASS" if ok else "FAIL", name, detail), flush=True)
    if not ok:
        FAILS.append(name)


def counts(path: Path) -> dict:
    con = sqlite3.connect(str(path))
    try:
        tables = [r[0] for r in con.execute("select name from sqlite_master where type='table' and name not like 'sqlite_%'")]
        return {t: con.execute('select count(*) from "%s"' % t).fetchone()[0] for t in sorted(tables)}
    finally:
        con.close()


class Client:
    def __init__(self, base: str):
        self.base = base
        self.open = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()),
                                                urllib.request.ProxyHandler({}))

    def call(self, path: str, body=None, method=None):
        data = None if body is None else json.dumps(body).encode("utf-8")
        req = urllib.request.Request(self.base + path, data=data, headers={"Content-Type": "application/json"},
                                     method=method)
        try:
            with self.open.open(req, timeout=300) as r:
                return r.status, json.loads(r.read().decode("utf-8") or "null")
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read().decode("utf-8") or "null")

    def get(self, path):
        code, j = self.call(path)
        if code != 200:
            raise RuntimeError("GET %s -> %s %s" % (path.split("?")[0], code, j))
        return j


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--src", required=True)
    ap.add_argument("--work", required=True)
    ap.add_argument("--port", type=int, required=True)
    a = ap.parse_args()
    if a.port in (3100, 8765):
        ap.error("這個埠是別人在用的，換一個")
    work = Path(a.work).resolve()
    if work.exists():
        ap.error("工作目錄要是全新的")
    if str(work).replace("\\", "/").startswith("/opt/"):
        ap.error("工作目錄不可放在 /opt 底下")
    work.mkdir(parents=True, mode=0o700)
    db = work / "vuln.db"
    os.environ["WEBVULN_DB_URL"] = "sqlite:///" + db.as_posix()
    os.environ["WEBVULN_UPLOAD_DIR"] = str(work / "uploads")
    os.environ["WEBVULN_AUTO_MAIL_THREAD"] = "0"
    for k in ("WEBVULN_NO_AUTH", "WEBVULN_FORCE_OPEN", "WEBVULN_DISABLE_WRITE"):
        os.environ.pop(k, None)
    sys.path = [str(APP)] + [p for p in sys.path if Path(p or ".").resolve() not in (APP, APP / "ops")]

    from webvuln.dbbackup import backup_sqlite
    backup_sqlite(a.src, db)
    before_counts = counts(db)

    # ── 升版：新版程式開機建表；舊表筆數不變 ──
    from webvuln import appsettings, cases, directory, security
    from webvuln.db import SessionLocal, init_db
    from webvuln.models import DirectoryEntry, Finding, ImportBatch, SheetColumns
    init_db()
    after_counts = counts(db)
    check("升版後舊表筆數不變", all(after_counts.get(t) == n for t, n in before_counts.items()))
    check("新表已建立", {"transfer", "transfer_item"} <= set(after_counts))
    con = sqlite3.connect(str(db))
    columns = {r[1] for r in con.execute("pragma table_info(transfer_item)")}
    con.close()
    check("轉單明細新欄位已建立", {"synced_batch_id", "synced_override", "origin_owner", "origin_department"} <= columns)

    # ── alembic 升、降、再升（另一份複本，不影響下面的流程）──
    al_db = work / "alembic.db"
    backup_sqlite(db, al_db)
    code = ("import os, sys; app = os.getcwd(); "
            "sys.path = [p for p in sys.path if os.path.abspath(p or '.') != app]; "
            "from alembic import command; from alembic.config import Config; c = Config(); "
            "c.set_main_option('script_location', os.path.join(app, 'alembic')); "
            "command.stamp(c, 'a7b8c9d0e1f2'); command.upgrade(c, 'head'); command.downgrade(c, 'd0e1f2a3b4c5'); "
            "command.upgrade(c, 'head'); command.downgrade(c, 'c9d0e1f2a3b4'); "
            "command.upgrade(c, 'head'); command.downgrade(c, 'b8c9d0e1f2a3'); "
            "command.upgrade(c, 'head'); command.downgrade(c, 'a7b8c9d0e1f2'); "
            "gone = __import__('sqlite3').connect(os.environ['AL_PATH']).execute("
            "\"select count(*) from sqlite_master where name in ('transfer','transfer_item')\").fetchone()[0]; "
            "command.upgrade(c, 'head'); sys.exit(0 if gone == 0 else 3)")
    # 先退回「升版前」的樣子，降版才有意義
    con = sqlite3.connect(str(al_db))
    con.executescript("drop table if exists transfer_item; drop table if exists transfer;")
    con.close()
    r = subprocess.run([sys.executable, "-c", code], cwd=str(APP), capture_output=True, encoding="utf-8",
                       errors="replace", env=dict(os.environ, WEBVULN_DB_URL="sqlite:///" + al_db.as_posix(),
                                                  AL_PATH=str(al_db)))
    con = sqlite3.connect(str(db))
    empty = con.execute("select count(*) from finding where excel_src is null").fetchone()[0]
    con.close()
    check("舊資料列都補上 Excel 原值", empty == 0, "" if empty == 0 else "還有 %d 列" % empty)
    check("alembic 升版／降版／再升版", r.returncode == 0, (r.stderr or "")[-400:] if r.returncode else "")

    # ── 準備：關寄信與 AD、建演練帳號、挑 20 筆 ──
    pw = secrets.token_urlsafe(18)
    tag = secrets.token_hex(3)
    with SessionLocal() as s:
        cfg = appsettings.get_email_config(s)
        appsettings.set_json(s, "email", dict(cfg, enabled=False, smtp_host=""))
        ad_cfg = appsettings.get_json(s, "ad", {}) or {}
        appsettings.set_json(s, "ad", dict(ad_cfg, enabled=False))
        s.commit()
        batch = s.query(ImportBatch).filter(ImportBatch.is_latest.is_(True)).one()
        rows = s.query(Finding).filter(Finding.batch_id == batch.id).order_by(Finding.id).all()
        by_key: dict = {}
        for f in rows:
            by_key.setdefault(cases.key_str(f), []).append(f)
        soon = dt.date.today() + dt.timedelta(days=30)
        from webvuln.models import Case
        used = {c.vuln_key for c in s.query(Case).all()
                if c.owner_override or c.department_override or c.status == "送審中"}
        cand: dict = {}
        for k, fs in by_key.items():   # 一鍵一列、未結案、30 天內到期或已逾期（催辦預覽才看得到）
            f = fs[0]
            if (len(fs) == 1 and k not in used and f.close_status == "未結案" and f.department and f.owner
                    and f.effective_due is not None and f.effective_due <= soon):
                cand.setdefault(f.department, []).append(f.id)
        depts = sorted(cand, key=lambda d: -len(cand[d]))
        if not depts or len(cand[depts[0]]) < N:
            check("找得到同一部門 %d 筆可轉的弱點" % N, False)
            return 1
        dept_a = depts[0]
        others = sorted({f.department for f in rows if f.department and f.department != dept_a})
        if not others:
            check("找得到第二個部門", False)
            return 1
        dept_b = others[0]
        pick_ids = cand[dept_a][:N]
        new_owner = "演練新負責人" + "甲乙丙丁戊己"[int(tag, 16) % 6]
        s.add(DirectoryEntry(kind="person", employee_id="RH" + tag, chinese_name=new_owner, department=dept_b,
                             email="rehearse-new@example.invalid", enabled=True, source="manual"))
        s.commit()
        accounts = {"boss": ("super_admin", "演練管理員", None), "winA": ("dept_admin", "演練窗口甲", dept_a),
                    "winB": ("dept_admin", "演練窗口乙", dept_b), "newp": ("user", new_owner, dept_b)}
        for key, (role, name, dept) in accounts.items():
            security.create_user(s, "rh_%s_%s" % (key, tag), pw, role=role, display_name=name, department=dept,
                                 email="rehearse-%s@example.invalid" % key)
        columns = {sc.sheet_key: list(sc.columns) for sc in
                   s.query(SheetColumns).filter(SheetColumns.batch_id == batch.id).all()}

        def iso(v):
            return v.isoformat() if v else None
        payload = {"source_file": batch.source_file, "rules_version": batch.rules_version, "sheet_columns": columns,
                   "findings": [{"sheet_key": f.sheet_key, "plugin_id": f.plugin_id, "name": f.name, "host": f.host,
                                 "severity": f.severity, "severity_raw": f.severity_raw, "department": f.department,
                                 "owner": f.owner, "remediation_due": iso(f.remediation_due),
                                 "first_extension_due": iso(f.first_extension_due),
                                 "exception_due": iso(f.exception_due), "close_status": f.close_status,
                                 "close_date": iso(f.close_date), "remark": f.remark, "raw": f.raw} for f in rows]}
        pick_keys = [(by_key_f.sheet_key, by_key_f.plugin_id, by_key_f.host)
                     for by_key_f in rows if by_key_f.id in set(pick_ids)]
    print("來源最新一批 %d 列；甲部門可轉候選 %d 筆；本次轉 %d 筆" % (len(rows), len(cand[dept_a]), N))

    log = open(work / "server.log", "wb")
    server = subprocess.Popen([sys.executable, "-m", "uvicorn", "webvuln.main:app", "--host", "127.0.0.1",
                               "--port", str(a.port)], cwd=str(APP), stdout=log, stderr=subprocess.STDOUT)
    try:
        base = "http://127.0.0.1:%d" % a.port
        for _ in range(120):
            if server.poll() is not None:
                check("服務啟動", False, "（見工作目錄 server.log）")
                return 1
            try:
                if Client(base).call("/api/health")[0] == 200:
                    break
            except OSError:
                pass
            time.sleep(1)
        c = {}
        for key in accounts:
            c[key] = Client(base)
            code_, _j = c[key].call("/api/login", {"username": "rh_%s_%s" % (key, tag), "password": pw})
            check("登入 %s" % key, code_ == 200)

        from urllib.parse import quote

        def stats():
            return tuple(c["boss"].get("/api/report?department=%s" % quote(d))["unresolved"] for d in (dept_a, dept_b))

        def reminder():
            plan = c["boss"].get("/api/send-reminders/preview")["plan"]
            return {p["owner"]: (p["count"], p["to"]) for p in plan}

        def visible(who):
            got = c[who].get("/api/findings")
            keys = {(f["sheet_key"], f["plugin_id"], f["host"]) for f in got}
            return sum(1 for k in pick_keys if k in keys)

        def transfer():
            ids = ids_now()
            body = {"ids": ids, "owner": new_owner, "department": dept_b, "reason": "演練"}
            code_, p = c["winA"].call("/api/transfers/preview", body)
            check("預覽 %d 筆" % N, code_ == 200 and p["will_change"] == N, "" if code_ == 200 else str(p)[:200])
            code_, j = c["winA"].call("/api/transfers", dict(body, expect=p["expect"],
                                                             confirm_same_name=True))
            check("甲窗口轉 %d 筆給乙部門" % N, code_ == 200 and j["changed"] == N, "" if code_ == 200 else str(j)[:200])
            return j["transfer_no"]

        def ids_now():
            wanted = set(pick_keys)
            return [f["id"] for f in c["boss"].get("/api/findings")
                    if (f["sheet_key"], f["plugin_id"], f["host"]) in wanted][:N]

        s0, m0 = stats(), reminder()
        no = transfer()
        check("乙窗口看得到 20 筆", visible("winB") == N)
        check("新負責人看得到 20 筆", visible("newp") == N)
        check("甲窗口看不到了", visible("winA") == 0)
        s1, m1 = stats(), reminder()
        check("甲統計少 20、乙多 20", (s0[0] - s1[0], s1[1] - s0[1]) == (N, N), "%s -> %s" % (s0, s1))
        got = m1.get(new_owner, (0, None))
        check("催辦預覽（不寄）收件人是新的人", got[0] >= 1 and got[1] == "rehearse-newp@example.invalid", "筆數 %d" % got[0])
        code_, u = c["winA"].call("/api/transfers/%d/undo" % no, {})
        check("轉出人整批收回 20 筆", code_ == 200 and u["reverted"] == N and not u["kept"], str(u)[:200] if code_ != 200 else "")
        check("收回後統計與催辦預覽還原", stats() == s0 and reminder() == m0)

        no = transfer()

        def reimport():
            code_, j = c["boss"].call("/api/import", payload)
            if code_ == 409:
                latest = j["detail"].get("latest_batch_id")
                code_, j = c["boss"].call("/api/import", dict(payload, confirm_older=True, confirm_missing_sheets=True,
                                                              expected_latest_batch_id=latest))
            check("重新匯入同一份資料", code_ == 200, "" if code_ == 200 else str(j)[:200])
            return j.get("batch_id") if code_ == 200 else None

        def delete_batch(bid):
            code_, j = c["boss"].call("/api/batches/%d" % bid, method="DELETE")
            check("刪掉一批匯入", code_ == 200, "" if code_ == 200 else str(j)[:200])

        second = reimport()
        check("重新匯入後仍是轉單值", visible("winB") == N and visible("winA") == 0 and stats() == s1)
        check("沒有誤判與 Excel 不一致", c["boss"].get("/api/transfers/conflicts")["items"] == [])
        code_, u = c["winA"].call("/api/transfers/%d/undo" % no, {})
        check("重新匯入後整批收回", code_ == 200 and u["reverted"] == N, str(u)[:200])
        check("收回後統計還原", stats() == s0)

        # ── 收回後刪最新批：回到上一批，收回過的轉單不能復活 ──
        delete_batch(second)
        check("收回後刪批：仍是原單位", stats() == s0 and visible("winA") == N and visible("winB") == 0)

        # ── 轉單後匯入兩次，刪中間那批（非最新）──
        no = transfer()
        middle = reimport()
        reimport()
        delete_batch(middle)
        check("刪舊批後仍是轉單值", stats() == s1 and visible("winB") == N and visible("winA") == 0)
        check("刪舊批後沒有誤判與 Excel 不一致", c["boss"].get("/api/transfers/conflicts")["items"] == [])
        code_, u = c["winA"].call("/api/transfers/%d/undo" % no, {})
        check("刪舊批後整批收回", code_ == 200 and u["reverted"] == N, str(u)[:200])
        check("最後統計還原", stats() == s0)
        check("演練期間沒有新增寄信紀錄", counts(db)["mail_log"] == before_counts.get("mail_log", 0))
    finally:
        server.terminate()
        server.wait(timeout=30)
        log.close()
    print("\n結論：%s（工作目錄 %s 含資料複本，看完請自行處理）" % ("全部 PASS" if not FAILS else "FAIL：" + "、".join(FAILS), work))
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
