"""角色指派（W23，deliverables/A3_角色設計建議 R1～R5）。

R1 弱點管理員／R4 部門窗口：沿用 app_user.role（super_admin／dept_admin）當生效值，role_grant 記來由。
R2 全公司唯讀／R3 主管：只記在 role_grant。R5 一般使用者＝預設，不用紀錄。
暫停（名錄異動）＝grant 改 suspended、app_user.role 跟著降回；重新確認才恢復。
"""
from __future__ import annotations

import datetime as dt
from typing import Optional

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from . import access, appsettings, batchedit, config, identity, names, query
from .models import AuditLog, DirectoryEntry, RoleGrant, User

ADMIN, COMPANY, MANAGER, WINDOW = config.ROLE_SUPER, "company_ro", "manager", config.ROLE_DEPT_ADMIN
GRANTABLE = (ADMIN, COMPANY, MANAGER, WINDOW)
LABEL = {ADMIN: "弱點管理員（R1）", COMPANY: "全公司唯讀（R2）", MANAGER: "主管（R3）", WINDOW: "部門窗口（R4）"}
NEEDS_APPROVAL = (ADMIN, COMPANY)
MAX_WINDOWS_PER_DEPT = 2   # 設計：「每個部門 1～2 人」
DIRECTORY_BLOCKED = "名錄顯示你已停用，請找管理員"
LAST_ADMIN = "這是最後一位弱點管理員，不能移除（否則沒人能管理）"
_ADMIN_ROLES = (ADMIN, config.ROLE_ADMIN)


def grants_of(db: Session, user_id, status: str = "active") -> list:
    if not user_id:
        return []
    return list(db.execute(select(RoleGrant).where(RoleGrant.user_id == user_id,
                                                   RoleGrant.status == status)).scalars().all())


def known_departments(db: Session) -> list:
    from . import directory
    return sorted(set(directory.departments(db)) | set(query.departments(db)))


def lock_admins(db: Session) -> None:
    """會讓弱點管理員變少（或改角色）的操作一律先呼叫：拿寫入鎖，丟掉鎖之前讀到的舊資料，之後的判斷才算數。
    兩個人同時互相撤銷時，後到的會等前一個寫完再重看一次。鎖到 commit／rollback 才放。"""
    db.flush()
    batchedit.lock_for_write(db)
    db.expire_all()


MAIL_ONLY = "mail:"   # 只收信帳號（AD 名單匯入、挑負責人時建的）


def directory_disabled(db: Session, user: User) -> bool:
    """帳號經員編（見 access.user_emp）對到名錄，而且名錄標停用。沒員編、名錄查無 → False。"""
    from . import directory
    p = directory.person_by_emp(db, access.user_emp(db, user))
    return p is not None and not p.enabled


def loginable(db: Session, user: User) -> bool:
    """這個帳號現在真的登得進來嗎：停用、只收信的不算；沒本地密碼的要 AD 啟用中、名錄沒標停用。"""
    if not user.is_active or (user.username or "").startswith(MAIL_ONLY):
        return False
    if user.password_hash:
        return True
    if not (appsettings.get_ad_config(db).get("enabled") or config.AUTH_BACKEND == "ad"):   # 同 security 登入判斷
        return False
    return not directory_disabled(db, user)


def clear_stale_weekly(db: Session) -> None:
    """升版前誰都能開部門週報：開機時把不是管理員／窗口的關掉（自動寄信的收件清單也讀這個開關）。不 commit。"""
    db.execute(update(User).where(User.weekly_report.is_(True),
                                  User.role.notin_(_ADMIN_ROLES + (WINDOW, config.ROLE_STAFF))).values(weekly_report=False))


def is_last_admin(db: Session, user: User) -> bool:
    db.flush()   # 正式連線 autoflush=False：同一批剛暫停／降級的人要先寫進去，才不會還被算成管理員
    # 本人看起來登不進來（名錄誤標、AD 暫關）不能當放行理由：沒有別的可登入管理員就保護他
    if config.canon_role(user.role) != ADMIN or not user.is_active or (user.username or "").startswith(MAIL_ONLY):
        return False
    others = _other_admins(db, user)
    if directory_disabled(db, user):   # 自己也被名錄停用：同樣停用的其他人還算數，名錄異動時才會只留一位
        return not any(loginable(db, o) for o in others)
    # 名錄停用的人會被擋登入（directory_blocked），不能拿來頂替在職的管理員
    return not any(loginable(db, o) and not directory_disabled(db, o) for o in others)


def _other_admins(db: Session, user: User) -> list:
    return list(db.execute(select(User).where(User.role.in_(_ADMIN_ROLES), User.is_active.is_(True),
                                              User.id != user.id)).scalars().all())


def directory_blocked(db: Session, user: User) -> bool:
    """名錄停用 → 不能登入、已登入的也失效。唯一例外：沒有別位在職又登得進來的管理員時，不擋管理員本人。
    登入（security.authenticate_detail）與每個請求（security.get_session_user）都只問這一個。"""
    if not directory_disabled(db, user):
        return False
    if config.canon_role(user.role) != ADMIN:
        return True
    return any(loginable(db, o) and not directory_disabled(db, o) for o in _other_admins(db, user))


def snapshot(db: Session, user: User) -> Optional[dict]:
    """指派當下這個人在名錄上的樣子；之後名錄變了就暫停。名錄沒這個人 → None。"""
    from . import directory
    p = directory.person_by_emp(db, access.user_emp(db, user))
    if p is None:
        return None
    return {"department": (p.ad_department or p.department or ""), "manager": p.manager_name or "",
            "enabled": bool(p.enabled)}


def _audit(db: Session, actor: str, action: str, user: User, detail: str, ip: Optional[str]) -> None:
    db.add(AuditLog(username=actor, action=action, target="user:%s" % user.username, detail=detail, ip=ip))


def drop_base_roles(db: Session, actor: str, user: User, keep: str, ip: Optional[str] = None) -> None:
    """帳號改基底角色：管理員／窗口裡不是 keep 的指派（生效或暫停中）一律撤銷，免得之後又被算回來。不 commit。"""
    lock_admins(db)
    ensure_grants(db)
    for role in (ADMIN, WINDOW):   # 管理員先撤：最後一位保護要在角色還沒變之前判斷
        if role != keep and any(g.role == role for g in grants_of(db, user.id) + grants_of(db, user.id, "suspended")):
            revoke(db, actor, user, role, ip)


def apply_base_role(db: Session, user: User) -> None:
    db.flush()
    have = {g.role for g in grants_of(db, user.id)}
    user.role = ADMIN if ADMIN in have else (WINDOW if WINDOW in have else config.ROLE_USER)
    if config.canon_role(user.role) not in (ADMIN, WINDOW):
        user.weekly_report = False   # 沒有部門權限的人不再收部門週報
    db.flush()


def ensure_grants(db: Session) -> int:
    """app_user.role 是管理員／窗口但沒有紀錄的帳號（升版前的、AD 名單帶進來的）補一筆，名錄異動才暫停得到。不 commit。"""
    have = {(u, r) for u, r in db.execute(select(RoleGrant.user_id, RoleGrant.role)
                                          .where(RoleGrant.status == "active")).all()}
    n = 0
    for u in db.execute(select(User)).scalars().all():
        r = config.canon_role(u.role)
        if r in (ADMIN, WINDOW) and (u.id, r) not in have:
            seen = snapshot(db, u)
            row = RoleGrant(user_id=u.id, role=r, status="active", granted_by="系統（既有帳號補登）",
                            departments=[u.department] if (r == WINDOW and u.department) else [], snapshot=seen)
            db.add(row)
            n += 1
    if n:
        db.flush()
    return n


def _approval(role: str, approval_no, reason) -> tuple:
    a, r = names.collapse(approval_no), names.collapse(reason)
    if role in NEEDS_APPROVAL and not (a and r):
        raise ValueError("指派%s一定要填核准單號和原因" % LABEL[role])
    return a[:100] or None, r[:300] or None


def grant(db: Session, actor: str, user: User, role: str, departments: Optional[list] = None,
          approval_no: Optional[str] = None, reason: Optional[str] = None, ip: Optional[str] = None) -> RoleGrant:
    """指派（同一人同一角色已有就更新部門與核准資料）。不 commit。"""
    if role not in GRANTABLE:
        raise ValueError("未知角色")
    if (user.username or "").startswith(MAIL_ONLY):
        raise ValueError("這是只收信帳號，不能登入，不能指派角色")
    if not user.is_active:
        raise ValueError("帳號已停用，不能指派角色")
    a, r = _approval(role, approval_no, reason)
    lock_admins(db)   # 同一部門窗口的人數上限也是「先數再寫」
    deps = [d for d in dict.fromkeys((x or "").strip() for x in (departments or [])) if d]
    if role in (MANAGER, WINDOW):
        if role == WINDOW and not deps and user.department:
            deps = [user.department]
        if not deps:
            raise ValueError("請勾選部門")
        bad = [d for d in deps if d not in known_departments(db) and d != user.department]
        if bad:
            raise ValueError("部門不在清單裡：" + "、".join(bad))
    else:
        deps = []
    ensure_grants(db)
    if role == WINDOW:
        if len(deps) != 1:
            raise ValueError("部門窗口只能指定一個部門")
        others = [u for u in db.execute(select(User).where(User.department == deps[0], User.is_active.is_(True))
                                        ).scalars().all()
                  if u.id != user.id and any(g.role == WINDOW for g in grants_of(db, u.id))]
        if len(others) >= MAX_WINDOWS_PER_DEPT:
            raise ValueError("「%s」已有 %d 位部門窗口（上限 %d 位），請先撤銷一位" % (
                deps[0], len(others), MAX_WINDOWS_PER_DEPT))
        from . import deptmap
        if user.department != deps[0]:
            user.department, user.department_source = deps[0], deptmap.SRC_MANUAL
    now = dt.datetime.now()
    for old in grants_of(db, user.id, "suspended"):
        if old.role == role:
            old.status = "revoked"
    g = next((x for x in grants_of(db, user.id) if x.role == role), None)
    if g is None:
        g = RoleGrant(user_id=user.id, role=role, status="active")
        db.add(g)
    g.departments, g.approval_no, g.reason = deps, a, r
    g.granted_by, g.granted_at, g.snapshot, g.review_note = actor, now, snapshot(db, user), None
    apply_base_role(db, user)
    _audit(db, actor, "role_grant", user, "%s 部門=%s 核准單號=%s 原因=%s" % (
        LABEL[role], "、".join(deps) or "—", a or "—", r or "—"), ip)
    return g


def revoke(db: Session, actor: str, user: User, role: str, ip: Optional[str] = None) -> None:
    """撤銷（含暫停中的）。最後一位管理員擋下。不 commit。"""
    if role not in GRANTABLE:
        raise ValueError("未知角色")
    lock_admins(db)   # 鎖放在這裡：不管從哪個入口撤銷，檢查跟寫入之間都不會被插隊
    if role == ADMIN and is_last_admin(db, user):
        raise ValueError(LAST_ADMIN)
    ensure_grants(db)
    hit = [g for g in grants_of(db, user.id) + grants_of(db, user.id, "suspended") if g.role == role]
    if not hit:
        raise ValueError("這個人沒有這個角色")
    for g in hit:
        g.status, g.revoked_by, g.revoked_at = "revoked", actor, dt.datetime.now()
    apply_base_role(db, user)
    _audit(db, actor, "role_revoke", user, LABEL[role], ip)


def reconfirm(db: Session, actor: str, g: RoleGrant, approval_no=None, reason=None, departments=None,
              ip: Optional[str] = None) -> RoleGrant:
    """暫停中的角色重新確認（等同重新指派，部門沒給沿用原本的）。"""
    if g.status != "suspended" and not g.review_note:
        raise ValueError("這筆角色不在待確認狀態")
    u = db.get(User, g.user_id)
    if u is None:
        raise ValueError("帳號不存在")
    return grant(db, actor, u, g.role, departments if departments is not None else list(g.departments or []),
                 approval_no or (None if g.role in NEEDS_APPROVAL else g.approval_no), reason or
                 (None if g.role in NEEDS_APPROVAL else g.reason), ip)


def _diff(old: dict, new: dict) -> list:
    out = []
    if old.get("enabled") and not new.get("enabled"):
        out.append("名錄顯示已停用")
    for k, label in (("department", "部門"), ("manager", "主管")):
        if old.get(k) and new.get(k) != old.get(k):
            out.append("%s異動：%s → %s" % (label, old[k], new.get(k) or "（空）"))
    return out


def role_blocked(db: Session) -> dict:
    """有角色（生效中紀錄或基底是管理員／窗口）的帳號 → (帳號, 角色名稱, 現在是否被名錄擋下)。預覽算「恢復」用，只讀。"""
    held: dict = {}
    for g in db.execute(select(RoleGrant).where(RoleGrant.status == "active")).scalars().all():
        held.setdefault(g.user_id, set()).add(g.role)
    out = {}
    for u in db.execute(select(User)).scalars().all():
        have = set(held.get(u.id, ()))
        if config.canon_role(u.role) in (ADMIN, WINDOW):
            have.add(config.canon_role(u.role))
        if have:
            out[u.id] = (u.username, "、".join(LABEL.get(r, r) for r in sorted(have)), directory_blocked(db, u))
    return out


def preview_changes(db: Session, before: dict) -> list:
    """名錄匯入預覽：套用後哪些角色會被暫停、哪些人恢復可用。在呼叫端的交易裡試算，呼叫端必須 rollback。
    before＝改名錄之前的 role_blocked()。"""
    out = [{"username": x["username"], "role_label": LABEL.get(x["role"], x["role"]), "reason": x["reason"],
            "change": "suspend" if x["suspended"] else "review"} for x in check_changes(db, commit=False)]
    after = role_blocked(db)
    for uid, (username, label, blocked) in before.items():
        if blocked and uid in after and not after[uid][2]:
            out.append({"username": username, "role_label": after[uid][1], "reason": "名錄恢復在職，可再登入使用",
                        "change": "restore"})
    return out


def check_changes(db: Session, commit: bool = True) -> list:
    """名錄更新後呼叫：部門或主管異動（或停用）的人，暫停非預設角色。回暫停清單。
    commit=False 只給預覽試算用（呼叫端 rollback）。"""
    lock_admins(db)
    ensure_grants(db)
    out = []
    todo = []
    for g in db.execute(select(RoleGrant).where(RoleGrant.status == "active")).scalars().all():
        u = db.get(User, g.user_id)
        cur = snapshot(db, u) if u is not None else None
        if cur is not None:
            todo.append((g, u, cur))
    todo.sort(key=lambda x: bool(x[2]["enabled"]))   # 離職／停用的先處理，最後一位管理員的名額才不會被他佔走
    for g, u, cur in todo:
        if not g.snapshot:
            g.snapshot = cur
            continue
        why = _diff(g.snapshot, cur)
        if not why:
            continue
        note = "；".join(why)
        if g.role == ADMIN and is_last_admin(db, u):   # 暫停了就沒人能重新確認 → 只提醒
            g.review_note = note + "（最後一位管理員，未暫停，請確認）"
            out.append({"username": u.username, "role": g.role, "reason": g.review_note, "suspended": False})
            _audit(db, "系統", "role_review", u, "%s %s" % (LABEL[g.role], g.review_note), None)
            continue
        g.status, g.suspended_at, g.suspend_reason = "suspended", dt.datetime.now(), note[:300]
        apply_base_role(db, u)
        if g.role == WINDOW:   # 部門交回名錄：調走的人不能繼續讀舊部門
            from . import directory
            p = directory.person_by_emp(db, access.user_emp(db, u))
            u.department, u.department_source = (p.department if p is not None else None), None
        out.append({"username": u.username, "role": g.role, "reason": note, "suspended": True})
        _audit(db, "系統", "role_suspend", u, "%s 暫停：%s" % (LABEL[g.role], note), None)
    if commit:
        db.commit()
    return out


def listing(db: Session) -> list:
    ensure_grants(db)
    out = []
    q = select(RoleGrant, User).join(User, User.id == RoleGrant.user_id).where(
        RoleGrant.status.in_(("active", "suspended"))).order_by(RoleGrant.role, User.username)
    for g, u in db.execute(q).all():
        out.append({"grant_id": g.id, "user_id": u.id, "username": u.username, "name": u.display_name,
                    "role": g.role, "role_label": LABEL.get(g.role, g.role), "status": g.status,
                    "departments": list(g.departments or []), "approval_no": g.approval_no, "reason": g.reason,
                    "granted_by": g.granted_by,
                    "granted_at": g.granted_at.isoformat(timespec="minutes") if g.granted_at else None,
                    "suspend_reason": g.suspend_reason, "review_note": g.review_note, "is_active": bool(u.is_active)})
    return out


def pending(db: Session) -> list:
    """待管理員確認的（暫停中或標記要看的）。"""
    return [x for x in listing(db) if x["status"] == "suspended" or x["review_note"]]


def manager_suggestions(db: Session) -> list:
    """建議主管名單：名錄裡有直屬部屬的在職人員。只建議，不給任何權限。"""
    rows = db.execute(select(DirectoryEntry).where(DirectoryEntry.kind == "person",
                                                   DirectoryEntry.enabled.is_(True))).scalars().all()
    reports: dict = {}
    for e in rows:
        k = names.owner_key(e.manager_name)
        if k:
            reports.setdefault(k, []).append(e)
    out = []
    for e in rows:
        mine = [s for s in reports.get(e.chinese_name, [])
                if not (s.manager_email and e.email) or s.manager_email.lower() == e.email.lower()]
        if mine:
            out.append({"employee_id": e.employee_id, "name": e.chinese_name, "department": e.department,
                        "reports": len(mine)})
    return sorted(out, key=lambda x: (x["department"] or "", x["name"]))


def dept_mismatches(db: Session) -> list:
    """負責人的部門跟弱點的負責單位對不上（最新一批、認得出員編的）。"""
    people = {e.employee_id: e for e in db.execute(select(DirectoryEntry).where(
        DirectoryEntry.kind == "person")).scalars().all()}
    count: dict = {}
    for f in identity._latest_findings(db):
        p = people.get(f.owner_emp) if f.owner_emp else None
        if p is not None and p.department and f.department and p.department != f.department:
            k = (p.chinese_name, p.department, f.department)
            count[k] = count.get(k, 0) + 1
    return [{"owner": o, "owner_department": od, "finding_department": fd, "count": n}
            for (o, od, fd), n in sorted(count.items())]
