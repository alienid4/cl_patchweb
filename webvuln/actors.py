"""W30：「誰做的」欄位顯示什麼。AD 帳號就是員編，所以最高管理員以外只給姓名。

只改「讀出來的回應」，資料庫存的帳號不動。查不到可用的姓名一律顯示 NONAME，不退回帳號。
新增任何會回傳「做事的人」的端點，都要經過 namer()。只做「帳號 → 姓名」，不做反查。
"""
from __future__ import annotations

from typing import Optional

from sqlalchemy import select
from sqlalchemy.orm import Session

from . import automail, directory, names
from .models import User

NONAME = "（未設姓名）"
# 不是帳號的操作者：照原樣顯示
SYSTEM = frozenset({"系統", "(系統)", "(未登入)", "(每週排程)", automail.SCHED_USER, "系統（既有帳號補登）"})


class Namer:
    def __init__(self, db: Session, full: bool):
        self.full = full
        if full:
            return
        self._scrub = directory.emp_scrubber(db)
        self._exact: dict = {}
        self._folded: dict = {}
        self._canonical: dict = {}
        for u, display, emp in db.execute(select(User.username, User.display_name, User.employee_id)
                                          .order_by(User.id)).all():
            self._exact[u] = (display, emp)
            self._folded.setdefault(u.casefold(), (display, emp))
            self._canonical.setdefault(u.casefold(), u)

    def _info(self, account: str) -> tuple:
        return self._exact.get(account) or self._folded.get(account.casefold()) or (None, None)

    def _safe(self, text: Optional[str], account: str, emp: Optional[str]) -> str:
        """這串字能不能當姓名給人看：等於帳號、夾帶帳號或員編的一律不行（回空字串）。"""
        name = names.collapse(text)
        low = name.casefold()
        canonical = self._canonical.get(account.casefold(), account.strip())   # 沒填姓名時系統就是原樣抄帳號
        acct = account.strip().casefold()
        local = acct.split("\\")[-1].split("@")[0]   # 網域\帳號、帳號@網域
        for secret in (acct, local, (emp or "").strip().casefold()):
            if not secret:
                continue
            if secret.isalpha():   # 純英文帳號（amy）的姓名本來就可能是 Amy／AMY，一字不差才算沒填姓名
                if low == secret and name in (canonical, canonical.split("\\")[-1].split("@")[0]):
                    return ""
            elif secret in low:    # 帶數字或符號（員編、網域帳號）：出現在姓名裡就不行
                return ""
        return "" if self._scrub(name) != name else name

    def name(self, account: Optional[str]) -> Optional[str]:
        """帳號 → 要顯示的字。"""
        if self.full or not account or account in SYSTEM:
            return account
        display, emp = self._info(account)
        return self._safe(display, account, emp) or NONAME

    def stored(self, account: Optional[str], snapshot: Optional[str]) -> Optional[str]:
        """當下就存了姓名的欄位（轉單經手人、回報提出人、留言者）：存的那個能用就用它。"""
        if self.full:
            return snapshot or account
        if not account:
            return snapshot
        return self._safe(snapshot, account, self._info(account)[1]) or self.name(account)


def namer(db: Session, full: bool) -> Namer:
    """full＝最高管理員（或免登入模式）：照原樣給帳號。"""
    return Namer(db, full)
