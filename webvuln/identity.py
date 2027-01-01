"""負責人身分（W18）：每筆弱點存「負責人員編」(finding.owner_emp)，權限與寄信比對用它，同名不再混在一起。

認法（依序）：
  1. 有人挑過（編輯／轉單時從名錄挑的那一筆，存 case_overlay.owner_emp＋owner_emp_for）
  2. 名錄在職同名只有一位 → 那一位；多位 → 一律留空（不猜；姓名層級的帳號綁定分不出是哪一列）。
     「多位」連停用的一起算：其中一位停用，不代表原本認不出的列就是剩下那位的，仍由管理員指定
  3. 名錄沒這個人 → 同名帳號只綁到一個員編才用
留空＝認不出是誰：同名時一般使用者不會因為姓名相同就看到／改到，催辦信轉部門窗口。

finding 的負責人任何寫入（匯入、編輯、轉單、復原、刪批）都在 flush 前自動重算，不靠各入口記得呼叫。
"""
from __future__ import annotations

import logging
from typing import Iterable, Optional

from sqlalchemy import event, inspect, select
from sqlalchemy.orm import Session

from . import names
from .models import Case, DirectoryEntry, Finding, ImportBatch, User

log = logging.getLogger("webvuln.identity")


class Resolver:
    """一次把需要的姓名查完，整批重用。keys＝姓名鍵（None＝全部）。"""

    def __init__(self, db: Session, keys: Optional[set] = None):
        q = select(DirectoryEntry.chinese_name, DirectoryEntry.employee_id, DirectoryEntry.enabled).where(
            DirectoryEntry.kind == "person")
        if keys is not None and len(keys) <= 500:
            q = q.where(DirectoryEntry.chinese_name.in_(keys))
        self.people: dict = {}      # 在職
        self.ever: dict = {}        # 含停用
        for name, emp, enabled in db.execute(q).all():
            if emp:
                self.ever.setdefault(name, set()).add(emp)
                if enabled:
                    self.people.setdefault(name, set()).add(emp)
        self.accounts: dict = {}
        for name, emp in db.execute(select(User.display_name, User.employee_id).where(
                User.is_active.is_(True), User.employee_id.isnot(None))).all():
            k = names.owner_key(name)
            if k and emp:
                self.accounts.setdefault(k, set()).add(emp)

    def emp(self, key: str) -> Optional[str]:
        if len(self.ever.get(key) or ()) > 1:
            return None
        ps = self.people.get(key) or set()
        if ps:
            return next(iter(ps)) if len(ps) == 1 else None
        got = self.accounts.get(key) or set()
        return next(iter(got)) if len(got) == 1 else None

    def ambiguous(self, key: str) -> bool:
        return len(self.ever.get(key) or ()) > 1 or len(self.accounts.get(key) or ()) > 1


def assign(db: Session, findings: list) -> int:
    """重算這些列的 owner_emp。回傳改到的列數。"""
    from . import cases
    if not findings:
        return 0
    picks = {k: (emp, who) for k, emp, who in db.execute(select(
        Case.vuln_key, Case.owner_emp, Case.owner_emp_for).where(Case.owner_emp.isnot(None))).all()}
    keys = {names.owner_key(f.owner) for f in findings}
    keys.discard("")
    res = Resolver(db, keys) if keys else None
    n = 0
    for f in findings:
        k = names.owner_key(f.owner)
        want = None
        if k:
            emp, who = picks.get(cases.key_str(f), (None, None)) if picks else (None, None)
            want = emp if emp and who == k else res.emp(k)
        if f.owner_emp != want:
            f.owner_emp = want
            n += 1
    return n


def _latest_findings(db: Session) -> list:
    b = db.execute(select(ImportBatch.id).where(ImportBatch.is_latest.is_(True))).scalar()
    return [] if b is None else list(db.execute(select(Finding).where(Finding.batch_id == b)).scalars().all())


def candidates(db: Session, key: str) -> list:
    """同名的人有哪幾位可以指定：名錄在職的；名錄沒有這個名字才看帳號綁的員編。"""
    out = [{"employee_id": e, "name": key, "department": d or ""} for e, d in db.execute(select(
        DirectoryEntry.employee_id, DirectoryEntry.department).where(
        DirectoryEntry.kind == "person", DirectoryEntry.enabled.is_(True), DirectoryEntry.chinese_name == key,
        DirectoryEntry.employee_id.isnot(None)).order_by(DirectoryEntry.employee_id)).all() if e]
    if not out:
        got = {emp: dept or "" for name, emp, dept in db.execute(select(
            User.display_name, User.employee_id, User.department).where(
            User.is_active.is_(True), User.employee_id.isnot(None))).all() if emp and names.owner_key(name) == key}
        out = [{"employee_id": e, "name": key, "department": got[e]} for e in sorted(got)]
    return out


def unresolved(db: Session) -> list:
    """最新一批裡「同名又認不出是誰」的列：同名的幾位本人都看不到，要管理員逐筆指定。回 [(finding, 姓名鍵)]。"""
    # 首頁每次都要數：先只讀 id 跟姓名，整列（含原始欄位）只載認不出的那幾筆
    b = db.execute(select(ImportBatch.id).where(ImportBatch.is_latest.is_(True))).scalar()
    rows = [(i, names.owner_key(o)) for i, o in db.execute(select(Finding.id, Finding.owner).where(
        Finding.batch_id == b, Finding.owner_emp.is_(None))).all()]
    keys = {k for _, k in rows if k}
    if not keys:
        return []
    res = Resolver(db, keys)
    want = {i: k for i, k in rows if k and res.ambiguous(k)}
    found = db.execute(select(Finding).where(Finding.id.in_(list(want))).order_by(Finding.id)).scalars().all()
    return [(f, want[f.id]) for f in found]


def refresh(db: Session, commit: bool = True) -> int:
    """名錄有異動（匯入、AD 登入、手動編輯）後重算最新一批。"""
    n = assign(db, _latest_findings(db))
    if commit:
        db.commit()
    else:
        db.flush()
    return n


def reassign(db: Session, rows: list) -> None:
    """承辦疊加層的指定改完之後呼叫：先寫進去再照新的指定重算這幾列（flush 前的自動重算讀不到還沒寫入的指定）。"""
    db.flush()
    assign(db, rows)
    db.flush()


def write_owner(case, override: Optional[str], emp: Optional[str] = None, for_name: Optional[str] = None) -> None:
    """承辦疊加層的負責人指定值＋員編的唯一寫入點（三欄一起寫，不會只改一半）。emp 空＝清掉員編。
    別處不准直接寫這三欄（tests/test_w23_review4.py 有掃描）。"""
    case.owner_override = override
    case.owner_emp, case.owner_emp_for = (emp, for_name) if emp else (None, None)
    pins = case.owner_pins
    if emp and override and pins:   # 記憶裡同一位的員編一起更新（W32-E）
        k = names.owner_key(override)
        case.owner_pins = {s: (dict(p, emp=emp, emp_for=for_name) if names.owner_key(p.get("owner")) == k else p)
                           for s, p in pins.items()}


def next_emp(old: tuple, override: Optional[str], before_name: Optional[str], person=None,
             reassigned: bool = False) -> tuple:
    """人改負責人後的 (員編, 員編對應姓名)；套用（assign_owner）與預檢共用這一套。old＝改之前的那一對。"""
    if person is not None and override:
        emp = (person.employee_id or "").strip() or None
        return (emp, names.owner_key(person.chinese_name)) if emp else (None, None)
    if reassigned or override is None or names.owner_key(override) != names.owner_key(before_name):
        return (None, None)
    return old


def assign_owner(case, override: Optional[str], before_name: Optional[str], person=None, reassigned: bool = False) -> bool:
    """人改負責人：有挑到人用那個人的員編（群組沒有員編＝清掉）；沒挑人時，清空、換了名字或明講換人
    （轉單）就清掉，名字沒變則沿用。回傳員編有沒有變。"""
    old = (case.owner_emp, case.owner_emp_for)
    write_owner(case, override, *next_emp(old, override, before_name, person, reassigned))
    return (case.owner_emp, case.owner_emp_for) != old


def pick(db: Session, keys: Iterable[str], person, rows: Optional[list] = None) -> None:
    """有人從名錄挑了某一位當負責人：記在承辦疊加層（重匯不洗掉），並套到最新一批。不 commit。
    rows＝呼叫端已經讀好的那幾列（批次用，免得每筆都整批重讀）。"""
    emp = (getattr(person, "employee_id", None) or "").strip()
    keys = set(keys)
    if not emp or not keys:
        return
    from . import cases
    rows = [f for f in (rows if rows is not None else _latest_findings(db)) if cases.key_str(f) in keys]
    first: dict = {}
    for f in rows:
        first.setdefault(cases.key_str(f), f)
    name = names.owner_key(person.chinese_name)
    for k, f0 in first.items():
        c = cases._get_or_create_case(db, f0)
        write_owner(c, c.owner_override, emp, name)
    db.flush()
    assign(db, rows)


_BACKFILL_FLAG = "owner_picks_backfilled"


def backfill_picks(db: Session) -> int:
    """轉單時挑過的員編補進承辦疊加層：升版後只做一次、只補空的，之後人工指定的不會被舊轉單蓋回去。
    已收回、或後來改用 Excel 的轉單不算。每次都會重算最新一批。"""
    from .models import Transfer, TransferItem
    from . import appsettings
    if not appsettings.get_json(db, _BACKFILL_FLAG, False):
        picks: dict = {}
        q = select(TransferItem.vuln_key, Transfer.to_owner, Transfer.to_employee_id).join(
            Transfer, Transfer.id == TransferItem.transfer_id).where(
            Transfer.to_employee_id.isnot(None), TransferItem.status.notin_(("reverted", "excel"))
        ).order_by(TransferItem.id)
        for key, owner, emp in db.execute(q).all():
            picks[key] = (emp, names.owner_key(owner))   # 同一筆轉過多次：最後一次為準
        if picks:
            for c in db.execute(select(Case).where(Case.owner_emp.is_(None))).scalars().all():
                if c.vuln_key in picks:
                    write_owner(c, c.owner_override, *picks[c.vuln_key])
        appsettings.set_json(db, _BACKFILL_FLAG, True, commit=False)
        db.flush()
    return refresh(db)


@event.listens_for(Session, "before_flush")
def _stamp_owner_emp(session, _ctx, _instances):
    todo = [o for o in session.new if isinstance(o, Finding)]
    for o in session.dirty:
        if isinstance(o, Finding) and inspect(o).attrs.owner.history.has_changes():
            todo.append(o)
    if todo:
        with session.no_autoflush:
            assign(session, todo)
