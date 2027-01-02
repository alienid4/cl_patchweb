"""誰看得到什麼、能做什麼（W23，deliverables/A3_角色設計建議 R1～R5）。

「看的範圍」跟「能做的事」分開算；所有入口（清單、快照、匯出、附件、寫入、寄信、轉單）都走這裡。
  R1 弱點管理員  看全公司；什麼都能改
  R2 全公司唯讀  看全公司；只看、匯出
  R3 主管        看指派的部門；只看、匯出
  R4 部門窗口    看／改自己部門；寄本部門的信、轉單
  R5 一般使用者  看自己名下（同部門別人的只能用「查同部門落點」看落點欄位）；改自己名下
兩個角色取聯集。R2／R3 取代 R5 的寫入權（主管不能改資料）。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

from sqlalchemy import event, func, select
from sqlalchemy.orm import Session

from . import config, names
from .models import DirectoryEntry, RoleGrant, User

COMPANY, MANAGER = "company_ro", "manager"


@dataclass(frozen=True)
class Scope:
    """depts＝整個部門看得到；沒有部門範圍的人只看「自己名下」（姓名鍵走 names.owner_key）。"""
    depts: frozenset = frozenset()
    name: str = ""
    emp: str = ""
    ambiguous: bool = False   # 同名不只一人：沒有員編可對就不算自己的

    def sees(self, owner, department, owner_emp=None) -> bool:
        if self.depts:
            return (department or "") in self.depts
        return owns(self.name, self.emp, self.ambiguous, owner, owner_emp)

    @property
    def key(self) -> str:
        """快取鍵用：範圍一樣的人共用一份快照。"""
        return "%s|%s|%s|%d" % (",".join(sorted(self.depts)), self.name, self.emp, self.ambiguous)


def owns(name: str, emp: str, ambiguous: bool, owner, owner_emp) -> bool:
    """這筆是不是「我名下」：兩邊都有員編就比員編；否則姓名相同且沒有同名的人。"""
    if owner_emp and emp:
        return owner_emp == emp
    return bool(name) and not ambiguous and names.owner_key(owner) == name


@dataclass(frozen=True)
class Perm:
    roles: tuple = ()                        # 生效中的角色（R1～R5 代號，權限大的在前）
    view_all: bool = False
    write_all: bool = False
    read_depts: frozenset = frozenset()
    write_depts: frozenset = frozenset()
    write_own: bool = False
    name: str = ""
    emp: str = ""
    ambiguous: bool = False

    @property
    def scope(self) -> Optional[Scope]:
        """None＝不限。"""
        if self.view_all:
            return None
        if self.read_depts:
            return Scope(depts=self.read_depts)
        return Scope(name=self.name, emp=self.emp, ambiguous=self.ambiguous)

    def owns(self, owner, owner_emp=None) -> bool:
        return owns(self.name, self.emp, self.ambiguous, owner, owner_emp)

    def reads(self, owner, department, owner_emp=None) -> bool:
        sc = self.scope
        return sc is None or sc.sees(owner, department, owner_emp)

    def writes(self, owner, department, owner_emp=None) -> bool:
        if self.write_all:
            return True
        if department and department in self.write_depts:
            return True
        return self.write_own and self.owns(owner, owner_emp)

    @property
    def personal_only(self) -> bool:
        """純一般使用者（只有 R5，沒有任何其他角色）：只有「我的弱點」與回報頁（W80）。"""
        return self.roles == ("R5",)

    @property
    def can_write(self) -> bool:
        return self.write_all or bool(self.write_depts) or self.write_own

    @property
    def can_export_all(self) -> bool:
        """整份原封匯出（批次匯出）：R5 沒有。"""
        return self.view_all or bool(self.read_depts)

    @property
    def can_send(self) -> bool:
        return self.write_all or bool(self.write_depts)

    @property
    def home(self) -> str:
        """依角色決定首頁（兩種角色取權限大的）。"""
        return {"R1": "summary", "R2": "report", "R3": "report", "R4": "work"}.get(
            self.roles[0] if self.roles else "", "mine")


def user_emp(db: Session, user) -> str:
    """登入者的員編：帳號綁定的員編；沒綁但帳號本身就是名錄裡的員編（AD 登入）也算。"""
    emp = (getattr(user, "employee_id", None) or "").strip()
    if emp:
        return emp
    uname = (getattr(user, "username", None) or "").strip()
    if uname:
        got = db.execute(select(DirectoryEntry.employee_id).where(
            DirectoryEntry.kind == "person", func.lower(DirectoryEntry.employee_id) == uname.lower())).scalars().first()
        if got:
            return got
    return ""


def _ambiguous(db: Session, name: str) -> bool:
    if not name:
        return False
    people = db.execute(select(DirectoryEntry.employee_id, DirectoryEntry.enabled).where(
        DirectoryEntry.kind == "person", DirectoryEntry.chinese_name == name)).all()
    # 停用的同名者也算（identity.Resolver 同一條規則），不然沒員編的列會用姓名算給剩下那位
    if sum(1 for _, on in people if on) > 1 or len({e for e, _ in people if e}) > 1:
        return True
    # 先用 SQL 篩掉不可能的帳號（比對鍵裡的每個字一定出現在原始顯示名稱裡），不然逐筆檢查時每次都正規化全部帳號
    emps = {e for n, e in db.execute(select(User.display_name, User.employee_id).where(
        User.is_active.is_(True), User.employee_id.isnot(None),
        *[func.instr(User.display_name, ch) > 0 for ch in set(name) if not ch.isspace()])).all()
        if e and names.owner_key(n) == name}
    return len(emps) > 1


def perm_for(db: Session, user) -> Perm:
    role = config.canon_role(getattr(user, "role", ""))
    name = names.owner_key(getattr(user, "display_name", None))
    if role == config.ROLE_SUPER:
        return Perm(roles=("R1",), view_all=True, write_all=True, write_own=True, name=name)
    uid = getattr(user, "id", None)
    grants = [] if not uid else db.execute(select(RoleGrant).where(
        RoleGrant.user_id == uid, RoleGrant.status == "active",
        RoleGrant.role.in_((COMPANY, MANAGER)))).scalars().all()
    company = any(g.role == COMPANY for g in grants)
    manager_depts = {d for g in grants if g.role == MANAGER for d in (g.departments or []) if d}
    window = role == config.ROLE_DEPT_ADMIN
    dept = (getattr(user, "department", None) or "").strip()
    own_dept = frozenset([dept]) if (window and dept) else frozenset()
    roles = tuple(code for code, on in (("R2", company), ("R3", bool(manager_depts)), ("R4", window)) if on)
    read = frozenset(manager_depts) | own_dept
    if window and not dept and not manager_depts and not company:
        return Perm(roles=roles)   # 窗口沒設部門：什麼都看不到（沿用舊行為）
    return Perm(roles=roles or ("R5",), view_all=company, read_depts=read, write_depts=own_dept,
                write_own=not roles, name=name, emp=user_emp(db, user), ambiguous=_ambiguous(db, name))


_MEMO = "perm_memo"


def perm_cached(db: Session, user) -> Perm:
    """逐筆檢查用的 perm_for：記在這個 db session 上，一寫入或交易結束就丟掉（不跨請求）。
    帳號本身的角色／部門／停用狀態照傳進來的 user 物件算，不會自己重讀；
    分多次 commit 的逐筆寫入要每筆用 live_user() 重讀操作者，停權／改角色才會立刻生效。"""
    memo = db.info.setdefault(_MEMO, {})
    uid = getattr(user, "id", None)
    key = (uid, getattr(user, "role", None), getattr(user, "department", None))
    got = memo.get(key)
    if got is None:
        got = perm_for(db, user)
        db.info.setdefault(_MEMO, {})[key] = got   # perm_for 查詢時可能 autoflush 清掉過
    return got


def _forget(session, *_):
    session.info.pop(_MEMO, None)


for _ev in ("after_flush", "after_commit", "after_soft_rollback"):
    event.listen(Session, _ev, _forget)


@event.listens_for(Session, "do_orm_execute")
def _forget_on_bulk_write(state):
    if not state.is_select:
        _forget(state.session)


def live_user(db: Session, user) -> Optional[User]:
    """操作者在資料庫裡現在的樣子；帳號沒了／停用／名錄停用（同登入檢查）→ None。沒有帳號編號的身分原樣回傳。
    逐筆寫入的迴圈每筆拿到寫入鎖之後呼叫。另開 Session（同一條連線）讀，本次請求先前載入的舊物件不算數。"""
    from . import roles
    uid = getattr(user, "id", None)
    if not uid:
        return user
    with Session(bind=db.connection(), autoflush=False, expire_on_commit=False) as s:
        u = s.get(User, uid)
        if u is None or not u.is_active or roles.directory_blocked(s, u):
            return None
    return u


def scope_for(db: Session, user) -> Optional[Scope]:
    """None＝不限（最高管理員、免登入模式、排程等沒有請求的背景工作）。"""
    return None if user is None else perm_for(db, user).scope
