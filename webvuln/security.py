"""驗證與稽核：本地帳號密碼(pbkdf2, stdlib 零相依)、session、audit。

密碼雜湊刻意用 stdlib hashlib.pbkdf2_hmac（Django 風格字串），不引 bcrypt/argon2 的 C 相依，
測試機 佈署零額外套件。日後轉 AD 只改 authenticate()（見 config.AUTH_BACKEND）——這是留好的 seam。
"""
from __future__ import annotations

import datetime as dt
import hashlib
import hmac
import logging
import secrets
from typing import Optional

from sqlalchemy import inspect, select
from sqlalchemy.orm import Session

from . import config, names
from .models import AuditLog, User, UserSession

_ALGO = "pbkdf2_sha256"
_ITER = 210_000


def hash_password(password: str, *, iterations: int = _ITER, salt: Optional[str] = None) -> str:
    salt = salt or secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), iterations)
    return f"{_ALGO}${iterations}${salt}${dk.hex()}"


def verify_password(password: str, stored: Optional[str]) -> bool:
    if not stored:
        return False
    try:
        algo, iter_s, salt, hexhash = stored.split("$", 3)
        if algo != _ALGO:
            return False
        calc = hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), int(iter_s))
        return hmac.compare_digest(calc.hex(), hexhash)  # 定時比對，防時序側錄
    except (ValueError, TypeError):
        return False


# ── 帳號 ──
def create_user(session: Session, username: str, password: Optional[str], role: str = config.ROLE_VIEWER,
                display_name: Optional[str] = None, email: Optional[str] = None,
                department: Optional[str] = None) -> User:
    if role not in config.ROLES:
        raise ValueError(f"未知角色：{role}")
    u = User(
        username=username,
        password_hash=hash_password(password) if password else None,
        display_name=display_name or username, email=email, department=department,
        role=role, is_active=True,
    )
    session.add(u)
    session.commit()
    session.refresh(u)
    return u


def authenticate(session: Session, username: str, password: str) -> Optional[User]:
    """回傳驗證通過的 User，否則 None。

    本地帳號自成一路：**有 password_hash 的帳號（測試帳號／管理員自建）只用本地驗證、不 fallback AD**。
    這讓「AD 已啟用」時仍能用本地帳號登入；也避免本地帳號打錯密碼時誤去 bind AD（拖慢甚至鎖 AD 帳號）。
    沒有本地密碼的帳號（AD 帳號 password_hash 為空）→ 若啟用 AD 則走 AD 綁定（員編），成功 get-or-create。
    """
    return authenticate_detail(session, username, password)[0]


def authenticate_detail(session: Session, username: str, password: str, ip: Optional[str] = None):
    """同 authenticate，但回 (User|None, 原因字串)。原因供登入失敗明確回報（密碼錯／查無／停用／AD…）。"""
    from . import appsettings, ad, roles
    if not username or not password:
        return None, "請輸入帳號與密碼"
    u = session.execute(select(User).where(User.username == username)).scalars().first()
    if u and u.password_hash:   # 本地帳號：只認本地，不往下走 AD
        if not u.is_active:
            return None, "此帳號已停用，請聯絡管理員"
        if verify_password(password, u.password_hash):
            if roles.directory_blocked(session, u):   # 密碼對了才講名錄狀態
                return None, roles.DIRECTORY_BLOCKED
            return u, "ok"
        return None, "密碼錯誤"
    ad_cfg = appsettings.get_ad_config(session)
    if ad_cfg.get("enabled") or config.AUTH_BACKEND == "ad":
        user, reason = ad.authenticate_ad_ex(session, ad_cfg, username, password, ip)   # 名錄停用在裡面判斷
        return user, ("ok" if user else reason)
    # 本地模式、此帳號無本地密碼
    if u and not u.password_hash:
        return None, "此帳號是 AD 帳號，但目前未啟用 AD 登入；請用本地帳號或請管理員啟用 AD"
    return None, "查無此帳號"


def admit_ad_login(session: Session, user: User, attrs: dict, ip: Optional[str]) -> bool:
    """AD 綁定成功、帳號異動還沒 commit 時呼叫：這個人放不放行。
    - 停用原因是「AD 名單停用」且符合恢復條件：AD 現在認他在職（比名單新）→ 照名錄同步規則恢復在職（V2.114 #9）。
    - 仍被名錄擋：rollback（不建帳號、不改欄位）；名錄留「請確認」給管理者看。
    - 恢復條件不符或名錄寫不進去：最後一位管理員照既有例外放行並留「請確認」。
    名單缺席／管理者停用只在 AD 給的員編就是這個人時才同步。"""
    from . import access, directory, roles
    p = directory.person_by_emp(session, access.user_emp(session, user))
    reason = p.disabled_reason if p is not None and not p.enabled else None
    emp = p.employee_id if p is not None else None
    same = p is not None and names.collapse(attrs.get("employee_id")) == emp
    username, bound = user.username, user.employee_id
    why = None
    if reason == directory.DIS_AD:
        why = directory.restore_blocker(attrs, p)
        if why:
            why += "，未自動恢復"
        elif not _sync_ad_login(session, attrs, username, ip):
            why = "名錄寫入失敗，未自動恢復"
            if inspect(user).transient:   # 首次登入的帳號被上面的 rollback 一起丟掉了
                session.add(user)
                session.flush()
            user.employee_id = bound   # 這次登入才綁的員編也被退掉了；沒有它下面認不出這人已停用
    admitted = not roles.directory_blocked(session, user)
    if admitted:
        if not why:
            return True
        session.commit()   # 先存帳號，「請確認」寫不進去時才不會連帳號一起退掉
    else:
        session.rollback()
        if same and reason in (directory.DIS_ABSENT, directory.DIS_MANUAL):
            _sync_ad_login(session, attrs, username, ip)
    if why:
        directory.note_login_conflict(session, emp, "AD 名單停用、AD 登入成功，但%s%s，請確認" % (
            why, "；以最後一位管理員放行" if admitted else ""), username, ip)
    return admitted


def _sync_ad_login(session: Session, attrs: dict, username: str, ip: Optional[str]) -> bool:
    """名錄同步。失敗只 rollback、記 log 與計數，回 False。"""
    from . import directory
    from .db import safe_error
    try:
        directory.sync_login(session, attrs, username, ip)
        session.commit()
        return True
    except Exception as e:  # noqa: BLE001
        session.rollback()
        logging.getLogger(__name__).exception("AD 登入寫名錄失敗：%s", username)
        directory.record_login_failure(session, "%s：%s" % (username, safe_error(e)))
        return False


# ── session ──
def session_ttl_hours(session: Session) -> int:
    """登入有效時數：DB 一般設定優先（畫面可調），讀不到退回 env 預設。"""
    try:
        from . import appsettings
        return int(appsettings.get_general_config(session).get("session_ttl_hours") or config.SESSION_TTL_HOURS)
    except Exception:  # noqa: BLE001
        return config.SESSION_TTL_HOURS


def create_session(session: Session, user: User) -> str:
    token = secrets.token_urlsafe(32)
    now = dt.datetime.now()
    session.add(UserSession(
        token=token, user_id=user.id, created_at=now,
        expires_at=now + dt.timedelta(hours=session_ttl_hours(session)),
    ))
    session.commit()
    return token


def get_session_user(session: Session, token: Optional[str]) -> Optional[User]:
    if not token:
        return None
    s = session.execute(select(UserSession).where(UserSession.token == token)).scalars().first()
    if not s or s.expires_at < dt.datetime.now():
        return None
    u = session.get(User, s.user_id)
    if not u or not u.is_active:
        return None
    from . import roles
    return None if roles.directory_blocked(session, u) else u


def revoke_session(session: Session, token: Optional[str]) -> None:
    if not token:
        return
    s = session.execute(select(UserSession).where(UserSession.token == token)).scalars().first()
    if s:
        session.delete(s)
        session.commit()


# ── 稽核 ──
def log_audit(session: Session, *, username: Optional[str], action: str,
              target: Optional[str] = None, detail: Optional[str] = None,
              ip: Optional[str] = None) -> None:
    session.add(AuditLog(username=username, action=action, target=target, detail=detail, ip=ip))
    session.commit()
