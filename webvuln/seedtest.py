"""建立／重設三個本地測試帳號（供角色測試；AD 已啟用時也能用——見 security.authenticate「本地優先」）。

    python -m webvuln.seedtest          # 已存在的帳號「略過」，只建缺的（不覆蓋既有密碼）
    python -m webvuln.seedtest --reset  # 連既有帳號的密碼/角色也重設（救援用）

密碼：env WEBVULN_TEST_PASSWORD，否則讀 env WEBVULN_TEST_PASSWORD_FILE 指到的檔案第一行，
再否則在終端機上互動輸入兩次；直接按 Enter 或非互動執行＝預設 'test-1234'（請自行改）。
開頭的 BOM 與結尾換行會去掉。
    python -m webvuln.seedtest --check  # 只查三個帳號是否都在（0＝都在、3＝有缺），不改資料
不收命令列參數（會留在 bash_history 與 journal）。
帳號：
  superadmin  → super_admin（最高權限；也是「AD 角色調錯被鎖在外」時的本地救援帳號）
  admin       → dept_admin（部門窗口；部門請登入後由 superadmin 於「帳號與權限」指定）
  user        → user（一般使用者；要對應某負責人就把 display_name 改成那個人名）

預設**不重複建立**：已存在就印「已建立（略過）」，不動它。要重設密碼/角色請加 --reset。
本地帳號有 password_hash，AD 帳號沒有，兩者不會互相誤認。
"""
from __future__ import annotations

import getpass
import os
import sys

from sqlalchemy import select
from sqlalchemy.exc import OperationalError

from . import config, roles, security
from .db import SessionLocal, init_db
from .models import User

ACCOUNTS = [
    ("superadmin", "本地最高管理員", config.ROLE_SUPER),
    ("admin", "本地部門窗口", config.ROLE_DEPT_ADMIN),
    ("user", "本地一般使用者", config.ROLE_USER),
]


DEFAULT_PW = "test-1234"


def _clean(pw: str) -> str:
    """去掉 Windows 編輯器帶進來的開頭 BOM 與結尾換行（看不見，帶著就登不進去）。"""
    return pw.lstrip("\ufeff").rstrip("\r\n")


def _ask_password() -> str:
    while True:
        pw = getpass.getpass("三個帳號的共同密碼（直接按 Enter＝預設）：")
        if getpass.getpass("再輸入一次確認：") == pw:
            return _clean(pw)
        print("  兩次輸入不一致，請重新輸入")


def _all_exist() -> bool:
    try:
        with SessionLocal() as db:
            have = set(db.execute(select(User.username)).scalars().all())
    except OperationalError as e:
        if "no such table" not in str(e):
            raise
        return False
    return all(username in have for username, _disp, _role in ACCOUNTS)


def _password() -> str:
    pw = _clean(os.environ.get("WEBVULN_TEST_PASSWORD", ""))
    path = os.environ.get("WEBVULN_TEST_PASSWORD_FILE")
    if not pw and path:
        with open(path, encoding="utf-8-sig") as f:
            pw = _clean(f.readline())
        if not pw:
            raise SystemExit("密碼檔第一行是空的")
    if not pw and sys.stdin and sys.stdin.isatty():
        pw = _ask_password()
    return pw or DEFAULT_PW


def main() -> int:
    args = sys.argv[1:]
    if args == ["--check"]:
        return 0 if _all_exist() else 3
    reset = "--reset" in args
    if any(a != "--reset" for a in args):
        print("不收命令列密碼（會留在 bash_history 與 journal）。請直接執行後互動輸入，"
              "或用 WEBVULN_TEST_PASSWORD_FILE／WEBVULN_TEST_PASSWORD。", file=sys.stderr)
        return 2
    pw = _password()
    init_db()
    db = SessionLocal()
    try:
        created = skipped = reset_n = 0
        for username, disp, role in ACCOUNTS:
            u = db.execute(select(User).where(User.username == username)).scalars().first()
            if u is None:
                u = User(username=username, display_name=disp, role=role, is_active=True,
                         password_hash=security.hash_password(pw))
                db.add(u); db.commit()
                created += 1
                print("  建立     %-11s 角色=%s" % (username, config.canon_role(role)))
            elif reset:
                u.is_active = True
                old = config.canon_role(u.role)
                if old != config.canon_role(role) and old in roles.GRANTABLE:   # 降級要走撤銷：鎖＋最後一位管理員保護
                    try:
                        roles.revoke(db, "指令列", u, old)
                        u.role = role
                    except ValueError as e:
                        db.rollback()
                        u = db.execute(select(User).where(User.username == username)).scalars().one()
                        u.is_active = True
                        print("  保留     %-11s 原角色不動：%s" % (username, e))
                else:
                    u.role = role
                if not u.display_name:
                    u.display_name = disp
                u.password_hash = security.hash_password(pw)
                db.commit()
                reset_n += 1
                print("  重設     %-11s 角色=%s（--reset）" % (username, config.canon_role(role)))
            else:
                skipped += 1
                print("  已建立   %-11s 略過（未改動；要重設密碼請加 --reset）" % username)
        print("完成：新建 %d、略過 %d%s。" % (
            created, skipped, ("、重設 %d" % reset_n) if reset_n else ""))
        if os.environ.get("WEBVULN_SEEDTEST_REPORT"):   # create-accounts.sh 用這行決定完成訊息
            print("RESULT created=%d skipped=%d" % (created, skipped))
        if created or reset_n:
            shown = pw if pw == DEFAULT_PW else "（你剛才設定的）"
            print("密碼＝ %s　（登出後用 superadmin / admin / user ＋此密碼登入切換角色）" % shown)
        print("提醒：superadmin 是本地救援帳號，請在調整 AD 帳號角色前先確認它可登入。")
        return 0
    finally:
        db.close()


if __name__ == "__main__":
    sys.exit(main())
