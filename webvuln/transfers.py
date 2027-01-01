"""整批轉單（W26）：負責人與部門一起換、轉單紀錄、整批收回、資安 Excel 不一致判斷。

弱點一律用身分鍵 vuln_key（cases.key_str）對應，不用會隨匯入重生的 finding id。
一筆一個交易（沿用批次修改的作法）；紀錄不自動清除。本模組不寄任何信。
"""
from __future__ import annotations

import datetime as dt
import logging
from typing import Callable, Optional

from sqlalchemy import select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from . import access, batchedit, cases, config, directory, identity, logic, names, query
from .models import Attachment, AuditLog, Case, Finding, Transfer, TransferItem, User

REASON_MAX = 300
ADMIN_TOUCHED = "之後又被改過，請用轉單改回"
EXCEL_NOTICE = "資安的 Excel 仍是原負責人，請另外通知資安更新"
# 轉單之後出現這些操作紀錄＝這筆「被人動過」，不能自助收回
_TOUCH_ACTIONS = ("set_overlay", "attach_add", "attach_del", "transfer", "transfer_undo", "transfer_resolve")
_log = logging.getLogger(__name__)


def _n(v) -> str:
    return names.collapse(v)


def who(department, owner) -> str:
    return "%s／%s" % (department or "（未設部門）", owner or "（未指定）")


# ── 不可只改一半：批次修改與單筆編輯跨部門要擋 ──
def cross_department_error(db: Session, rows: list, fields: dict, chk: Optional[dict]) -> Optional[str]:
    """批次修改／單筆編輯這樣改會不會換到別部門（或只改一半）。會 → 回給人看的原因。
    chk：directory.check_owner 的結果（名錄啟用時帶得出新負責人的部門）。"""
    f = rows[0]
    cur = _n(f.department)
    c = cases_of(db, cases.key_str(f))
    hint = "請改用清單上的「轉單」（負責人和部門一起換）"

    def moves_when_cleared() -> bool:
        """部門是指定過的：清掉指定值後會不會變成別部門（Excel 空白也算）。"""
        return bool(c and c.department_override) and _n(_excel_values(db, f)[1]) != cur

    if "department" in fields:
        new = _n(fields["department"])
        if moves_when_cleared() if not new else new != cur:   # 清空＝回到 Excel 的部門
            return "這裡不能把弱點改到別的部門，" + hint
    if "owner" in fields:
        new = _n(fields["owner"])
        if not new:
            if c and c.owner_override and moves_when_cleared():
                return "這筆的部門是指定過的，只清掉負責人會改一半，" + hint
        elif directory.active(db):
            person = (chk or {}).get("person")
            emp = (getattr(person, "employee_id", None) or "").strip()
            if new == _n(f.owner) and not (emp and any(emp != r.owner_emp for r in rows)):
                return None   # 姓名和員編都沒變＝沒換人
            if person is None:
                person = directory.group_by_name(db, new)
            dept = _n(person.department) if person is not None else ""
            if dept and dept != cur:
                return "「%s」是%s的人，換到別部門%s" % (new, dept, "，" + hint)
    return None


def cases_of(db: Session, key: str) -> Optional[Case]:
    return db.execute(select(Case).where(Case.vuln_key == key)).scalars().first()


# ── 轉單前的檢查 ──
def allowed_departments(db: Session) -> set:
    out = {_n(d) for d in directory.departments(db)}
    out |= {_n(d) for d in db.execute(select(User.department)).scalars().all()}
    out.discard("")
    return out


def check_target(db: Session, owner: Optional[str], department: Optional[str], pick: Optional[str],
                 reason: Optional[str]) -> dict:
    """新負責人／新部門／原因。不合格丟 ValueError。回 {owner, department, reason, person, warning}。"""
    owner, department, reason = _n(owner), _n(department), (reason or "").strip()
    if not owner:
        raise ValueError("請選新負責人")
    if not department:
        raise ValueError("請選新部門")
    if not reason:
        raise ValueError("轉單原因必填")
    if len(reason) > REASON_MAX:
        raise ValueError("轉單原因最多 %d 字" % REASON_MAX)
    if len(owner) > 100 or len(department) > 200:
        raise ValueError("負責人或部門名稱太長")
    chk = directory.check_owner(db, owner, None, pick)
    if not chk["ok"]:
        raise ValueError(chk["error"])
    known = allowed_departments(db)
    if known and department not in known:
        raise ValueError(directory.DEPT_REQUIRED)
    person = None if chk.get("identity_only") else chk.get("person")   # 名錄沒啟用時照舊不帶人
    return {"owner": owner, "department": department, "reason": reason, "person": person,
            "warning": same_name_warning(db, owner, person)}


def same_name_warning(db: Session, owner: str, person) -> str:
    """權限與寄信現在用姓名比對：同名的另一位也會看得到、改得到。"""
    key = names.owner_key(owner)
    others = len(directory.persons_by_name(db, owner)) > 1
    accounts = [u for u in db.execute(select(User).where(User.is_active.is_(True))).scalars().all()
                if names.owner_key(u.display_name) == key]
    emp = (getattr(person, "employee_id", None) or "").strip()
    if len(accounts) > 1 and len({(u.employee_id or "").strip() or u.username for u in accounts}) > 1:
        others = True
    if emp and any((u.employee_id or "").strip() not in ("", emp) for u in accounts):
        others = True
    return "有同名的人「%s」：同名的另一位也會看得到、改得到" % owner if others else ""


def no_mail_notice(db: Session, target: dict) -> str:
    """新負責人寄得到信嗎（群組信箱／本人帳號或名錄信箱）；寄不到回提示字串。"""
    from . import mailer
    if (getattr(target["person"], "email", None) or "").strip():
        return ""
    rule = mailer.resolve_recipients(db, target["owner"], target["department"], {},
                                     emp=getattr(target["person"], "employee_id", None))["rule"]
    if rule in ("群組", "本人"):
        return ""
    return "以下新負責人沒有信箱，催辦可能寄不到：%s" % target["owner"]


# ── 轉單 ──
def _attach_sig(db: Session, key: str) -> list:
    rows = db.execute(select(Attachment).where(Attachment.vuln_key == key)).scalars().all()
    return sorted([a.stored_name, a.uploaded_at.isoformat()] for a in rows)


def _excel_values(db: Session, f: Finding) -> tuple:
    """這筆在資安 Excel 寫的（負責人, 部門）。凡是拿 Excel 值跟轉單值比的地方都走這裡（當批原值，見 cases.src_of）。"""
    src = cases.src_of(db, f)
    return src.get("owner"), src.get("department")


def apply(db: Session, user, target: dict, todo: list, rows_by_key: dict, expect: dict,
          clear_target: bool, scope_ok: Callable[[Finding], bool], ip: Optional[str],
          pre_write: Optional[Callable] = None, batch_of: Optional[dict] = None,
          progress: Optional[dict] = None) -> dict:
    """todo：[(finding_id, vuln_key)]，已通過預檢的權限與指紋。一筆一個交易：負責人與部門一起成功或一起失敗。
    pre_write(db, finding_id, 第一列)：同一交易裡、轉單之前要先寫的東西（表格匯入 W25 的進度／日期）；
    不給就跟原本一樣。回傳值若是函式，commit 成功後呼叫。
    batch_of：{vuln_key: 呼叫端讀清單時的批次}；不給就照原本從 rows_by_key 算。"""
    uname = getattr(user, "username", None)
    uid = getattr(user, "id", None)
    by_name = getattr(user, "display_name", None) or uname
    person = target["person"]
    emp = getattr(person, "employee_id", None)
    if batch_of is None:
        batch_of = {k: r[0].batch_id for k, r in rows_by_key.items()}   # 呼叫端讀清單時的那一批
    db.rollback()
    changed, failed, hosts = 0, [], set()
    no, linked, stopped = None, "", 0
    for done, (fid, key) in enumerate(todo):
        batchedit.yield_to_others(done)
        try:
            batchedit.lock_for_write(db)
            rows = rows_by_key[key]
            if batchedit.latest_batch_id(db) != batch_of[key]:
                db.rollback()
                failed.append({"id": fid, "error": "轉單途中資料換了一批，這筆沒有轉"})
                continue
            for f in rows:
                db.refresh(f)
            if not all(scope_ok(f) for f in rows):
                db.rollback()
                failed.append({"id": fid, "error": "沒有權限，這筆沒有轉"})
                continue
            f0 = rows[0]
            host = query.display_host(f0)
            before = batchedit.state(db, f0)
            if expect.get(str(fid)) != batchedit.sig(before):
                db.rollback()
                failed.append({"id": fid, "host": host, "error": "轉單途中被別人改過，這筆沒有轉"})
                continue
            committed = None
            if pre_write is not None:
                committed = pre_write(db, fid, f0)
                before = batchedit.state(db, f0)
            excel_owner, excel_dept = _excel_values(db, f0)
            if no is None:
                t = Transfer(at=dt.datetime.now(), username=uname, user_id=uid, by_name=by_name,
                             reason=target["reason"], to_owner=target["owner"],
                             to_department=target["department"], to_employee_id=emp, clear_target=clear_target)
                db.add(t)
                db.flush()
                number = t.id
            else:
                number = no
            fields = {"owner": target["owner"], "department": target["department"],
                      "note": batchedit.merge_note(before["track_note"],
                                                   "轉單第%d號：%s" % (number, target["reason"]))}
            if clear_target:
                fields["target_date"] = ""
            cases.set_overlay(db, f0.id, fields, commit=False, rows_by_key=rows_by_key, person=person,
                              reassigned=True, memo=False)
            if person is not None and not linked:
                directory.link_account(db, person, uname)
            db.flush()
            after = batchedit.state(db, f0)
            audit = AuditLog(username=uname, action="transfer", target="vuln:%s" % key, ip=ip,
                             detail="轉單第 %d 號：%s → %s；原因：%s" % (
                                 number, who(before["department"], before["owner"]),
                                 who(target["department"], target["owner"]), target["reason"]))
            db.add(audit)
            db.flush()
            files = _attach_sig(db, key)
            db.add(TransferItem(transfer_id=number, vuln_key=key, host=host, name=f0.name or f0.plugin_id,
                                import_batch_id=f0.batch_id, before=before, after=after,
                                attach_sig=files, audit_id=audit.id,
                                from_owner=before["owner"], from_department=before["department"],
                                excel_owner=excel_owner, excel_department=excel_dept,
                                origin_owner=excel_owner, origin_department=excel_dept, status="applied"))
            db.commit()
            batchedit.note_commit(progress, fid, True, transfer_no=number)
            if committed is not None:
                committed()
            no = number
            linked = "1" if person is not None else ""
            changed += 1
            hosts.update(batchedit.host_names(host))
        except ValueError as e:
            db.rollback()
            failed.append({"id": fid, "error": str(e)})
        except OperationalError:
            db.rollback()
            _log.exception("轉單中途停止")
            stopped = len(todo) - done
            failed += [{"id": t_[0], "error": "資料庫忙碌，沒有轉"} for t_ in todo[done:]]
            break
    message = ""
    if stopped:
        message = ("部分轉單：已轉 %d 筆（轉單第 %d 號），其餘 %d 筆沒有轉" % (changed, no, stopped)
                   if no is not None else "資料庫忙碌，%d 筆沒有轉，請稍後再試" % stopped)
    return {"transfer_no": no, "changed": changed, "failed": failed, "hosts": len(hosts),
            "partial": bool(stopped), "message": message}


# ── 紀錄 ──
def _is_super(user) -> bool:
    return config.canon_role(getattr(user, "role", "") or "") == config.ROLE_SUPER


def _sees(perm, user, see_all: bool, t: Transfer, item: TransferItem) -> bool:
    """看得到部門範圍的：原單位或新單位在範圍內；一般使用者只看負責人欄有自己的；自己轉出的一定看得到。"""
    if see_all or (perm is not None and perm.view_all):
        return True
    uid = getattr(user, "id", None)
    if uid and t.user_id == uid and t.username == getattr(user, "username", None):
        return True
    if perm is None:
        return False
    if perm.read_depts:
        return bool(perm.read_depts & {_n(item.from_department), _n(t.to_department)})
    return perm.owns(item.from_owner) or perm.owns(t.to_owner, t.to_employee_id)


def is_transferor(user, t: Transfer) -> bool:
    """以帳號判斷（不用姓名）。帳號刪掉重建（編號不同）不算同一人。"""
    uid = getattr(user, "id", None)
    return bool(uid) and t.user_id == uid and t.username == getattr(user, "username", None)


def undo_block_reason(user, t: Transfer, open_mode: bool) -> str:
    """這個人能不能按收回；不能就回原因。user 必須是真的登入的帳號。"""
    if user is None or not getattr(user, "id", None):
        return "免登入模式認不出是誰，不能自助收回；請最高管理員登入後收回" if open_mode else "請先登入"
    if _is_super(user):
        return ""
    if open_mode:
        return "免登入模式認不出是誰轉的，不能自助收回；請最高管理員登入後收回"
    if not is_transferor(user, t):
        return "只有當初轉出的人和最高管理員可以收回"
    if config.canon_role(user.role) != config.ROLE_DEPT_ADMIN:
        return "你現在不是部門窗口，請找最高管理員收回"
    return ""


def items_of(db: Session, transfer_id: int) -> list[TransferItem]:
    return list(db.execute(select(TransferItem).where(TransferItem.transfer_id == transfer_id)
                           .order_by(TransferItem.id)).scalars().all())


def _latest_active(db: Session) -> dict:
    """每個弱點最後一次沒被收回的轉單。"""
    out: dict = {}
    for it in db.execute(select(TransferItem).where(TransferItem.status != "reverted")
                         .order_by(TransferItem.id)).scalars().all():
        out[it.vuln_key] = it
    return out


def _item_status(it: TransferItem, latest_id) -> str:
    if it.status == "reverted":
        return "已收回"
    if it.status == "synced":
        return "生效（資安 Excel 已更新成一樣）"
    if it.status == "excel":
        return "已改用 Excel 的資料"
    if it.conflict_batch_id is not None and it.conflict_batch_id == latest_id:
        return "與 Excel 不一致（Excel 寫 %s）" % who(it.conflict_department, it.conflict_owner)
    return ("沒收回：" + it.reason) if it.reason else "生效"


def _row(t: Transfer, items: list, latest_id, actor=None) -> dict:
    hosts: set = set()
    for it in items:
        hosts.update(batchedit.host_names(it.host))
    reverted = sum(1 for it in items if it.status == "reverted")
    status = "生效" if not reverted else ("已收回" if reverted >= len(items) else "部分收回")
    froms = list(dict.fromkeys(who(it.from_department, it.from_owner) for it in items))
    return {"no": t.id, "at": t.at.isoformat(timespec="seconds"), "by": actor.stored(t.username, t.by_name) if actor else (t.by_name or t.username),
            "from": "、".join(froms[:5]) + (" 等" if len(froms) > 5 else ""),
            "to": who(t.to_department, t.to_owner), "reason": t.reason, "count": len(items),
            "hosts": len(hosts), "status": status,
            "conflicts": sum(1 for it in items if it.status == "applied" and it.conflict_batch_id is not None
                             and it.conflict_batch_id == latest_id),
            "reverted_at": t.reverted_at.isoformat(timespec="seconds") if t.reverted_at else None,
            "reverted_by": actor.name(t.reverted_by) if actor else t.reverted_by}


def list_transfers(db: Session, user, see_all: bool, actor=None) -> list[dict]:
    perm = None if not getattr(user, "id", None) else access.perm_for(db, user)
    latest_id = batchedit.latest_batch_id(db)
    by: dict = {}
    for it in db.execute(select(TransferItem).order_by(TransferItem.id)).scalars().all():
        by.setdefault(it.transfer_id, []).append(it)
    out = []
    for t in db.execute(select(Transfer).order_by(Transfer.id.desc())).scalars().all():
        items = [it for it in by.get(t.id, []) if _sees(perm, user, see_all, t, it)]
        if items:
            out.append(_row(t, items, latest_id, actor))
    return out


def detail(db: Session, user, see_all: bool, t: Transfer, open_mode: bool,
           actor=None) -> Optional[dict]:
    perm = None if user is None or not getattr(user, "id", None) else access.perm_for(db, user)
    items = [it for it in items_of(db, t.id) if _sees(perm, user, see_all, t, it)]
    if not items:
        return None
    latest_id = batchedit.latest_batch_id(db)
    blocked = undo_block_reason(user, t, open_mode)
    out = [{"seq": n, "host": it.host, "name": it.name, "from": who(it.from_department, it.from_owner),
            "to": who(t.to_department, t.to_owner), "status": _item_status(it, latest_id)}
           for n, it in enumerate(items, 1)]
    return dict(_row(t, items, latest_id, actor), items=out, can_undo=not blocked, undo_blocked=blocked,
                notice=EXCEL_NOTICE)


# ── 整批收回 ──
def _touched(db: Session, item: TransferItem, f: Finding, admin: bool) -> str:
    now = batchedit.state(db, f)
    changed = [batchedit.FIELD_LABEL[g] for g, keys in batchedit.GROUPS.items()
               if any(k in item.after and now[k] != item.after[k] for k in keys)]
    if _attach_sig(db, item.vuln_key) != [list(x) for x in (item.attach_sig or [])]:
        changed.append("附件")
    if changed:
        return ADMIN_TOUCHED if admin else "之後又被改過（%s），請管理員處理" % "、".join(changed)
    later = db.execute(select(AuditLog.id).where(
        AuditLog.id > (item.audit_id or 0), AuditLog.target == "vuln:%s" % item.vuln_key,
        AuditLog.action.in_(_TOUCH_ACTIONS)).limit(1)).scalar()
    if not later:
        return ""
    return ADMIN_TOUCHED if admin else "之後又被動過，請管理員處理"


def undo(db: Session, t: Transfer, user, rows_by_key: dict, ip: Optional[str],
         actor_now: Optional[Callable[[], object]] = None, open_mode: bool = False) -> dict:
    """呼叫端已用 undo_block_reason 放行。逐筆一個交易；被動過、Excel 已改、已不在最新一批的不動。
    actor_now()＝每筆拿到寫入鎖後重讀操作者（None＝已停用）；不再能收回就停，剩下的不動、不改紀錄。"""
    no = t.id
    uname = getattr(user, "username", None)
    todo = [(it.id, it.vuln_key, it.host, it.name) for it in items_of(db, no) if it.status != "reverted"]
    batch_of = {k: r[0].batch_id for k, r in rows_by_key.items()}   # 呼叫端讀清單時的那一批
    db.rollback()
    reverted, kept, stopped = 0, [], 0
    for done, (item_id, key, host, name) in enumerate(todo):
        batchedit.yield_to_others(done)
        try:
            batchedit.lock_for_write(db)
            item = db.get(TransferItem, item_id)
            db.refresh(item)
            if item.status == "reverted":
                db.commit()
                continue
            actor = user if actor_now is None else actor_now()
            if actor is None or (actor_now is not None and undo_block_reason(actor, t, open_mode)):
                db.rollback()
                kept += [{"host": h, "name": n, "reason": "沒有權限"} for _i, _k, h, n in todo[done:]]
                break
            admin = _is_super(actor)
            my_dept = _n(getattr(actor, "department", None))
            rows = rows_by_key.get(key)
            lb_id = batchedit.latest_batch_id(db)
            why = ""
            if not rows or batch_of[key] != lb_id:
                why = "已不在最新一批資料裡"
            elif not admin and _n(item.from_department) != my_dept:
                why = "這筆原本不是你部門的，請管理員處理"
            elif item.status == "synced":
                why = "資安 Excel 已改成新負責人，請管理員處理"
            elif item.status == "excel":
                why = "已改用 Excel 的資料"
            elif item.conflict_batch_id is not None and item.conflict_batch_id == lb_id:
                why = "資安 Excel 已改成別人（與 Excel 不一致），請管理員處理"
            else:
                for f in rows:
                    db.refresh(f)
                why = _touched(db, item, rows[0], admin)
            if why:
                item.reason = why[:200]
                db.commit()
                kept.append({"host": host, "name": name, "reason": why})
                continue
            before, after = item.before, item.after
            c = cases._get_or_create_case(db, rows[0])
            owner = batchedit._restore_person(db, c, rows, "owner", before)
            dept = batchedit._restore_person(db, c, rows, "department", before)
            c.department = dept
            if before["target_date"] != after["target_date"]:
                c.target_date = batchedit._parse_date(before["target_date"])
            c.track_note = batchedit.merge_note(c.track_note, "收回轉單第%d號：回到 %s" % (no, who(dept, owner)))
            db.add(AuditLog(username=uname, action="transfer_undo", target="vuln:%s" % key, ip=ip,
                            detail="收回轉單第 %d 號：回到 %s" % (no, who(dept, owner))))
            item.status, item.reason, item.conflict_batch_id = "reverted", None, None
            db.commit()
            reverted += 1
        except OperationalError:
            db.rollback()
            _log.exception("轉單收回中途停止")
            stopped = len(todo) - done
            break
    out = {"no": no, "reverted": reverted, "kept": kept}
    if stopped:
        out["partial"] = True
        out["message"] = ("部分收回：已收回 %d 筆，還有 %d 筆沒做到，稍後再按一次" % (reverted, stopped)
                          if reverted else "資料庫忙碌，這次沒有收回任何一筆，請稍後再試")
    if not reverted and not kept:
        return out
    detail_ = "收回轉單第 %d 號：收回 %d 筆、沒收回 %d 筆" % (no, reverted, len(kept))
    try:
        batchedit.lock_for_write(db)
        if reverted:
            head = db.get(Transfer, no)
            db.refresh(head)
            head.reverted_at, head.reverted_by = dt.datetime.now(), uname
        db.add(AuditLog(username=uname, action="transfer_undo", target="transfer:%d" % no, detail=detail_, ip=ip))
        db.commit()
    except OperationalError:
        db.rollback()
        _log.exception("收回總稽核寫入失敗：%s", detail_)
    return out


# ── 重新匯入後：跟資安 Excel 比對 ──
def _remember(it: TransferItem, c: Case, batch_id: int) -> None:
    """清掉指定值之前記下來：刪掉這一批時要原樣補回。"""
    it.synced_batch_id = batch_id
    it.synced_override = {"owner": c.owner_override, "department": c.department_override,
                          "owner_excel": c.owner_excel, "department_excel": c.department_excel,
                          "owner_emp": c.owner_emp, "owner_emp_for": c.owner_emp_for, "owner_pins": c.owner_pins}


def judge_excel(db: Session, batch) -> None:
    """跟某一批（剛匯入，或刪批後回到最新的那批）的 Excel 原值比對。只處理轉過單的弱點：
      Excel 已改成跟系統一樣（新負責人與新部門）→ 清掉覆蓋，之後跟著 Excel
      Excel 仍是原負責人與原部門             → 維持轉單值
      其他（第三人／第三單位／只改一半）      → 維持轉單值，標「與 Excel 不一致」
    不 commit（呼叫端一起）。"""
    active = {k: it for k, it in _latest_active(db).items() if it.status == "applied"}
    if not active:
        return
    first: dict = {}
    for f in db.execute(select(Finding).where(Finding.batch_id == batch.id).order_by(Finding.id)).scalars().all():
        k = cases.key_str(f)
        if k in active:
            first.setdefault(k, f)
    for k, f in first.items():
        it = active[k]
        c = cases_of(db, k)
        if c is None or not (c.owner_override or c.department_override):
            continue
        x_owner, x_dept = _excel_values(db, f)
        excel = (_n(x_owner), _n(x_dept))
        system = (_n(c.owner_override or x_owner), _n(c.department_override or x_dept))
        if excel == system:
            _remember(it, c, batch.id)
            c.owner_pins = None   # 轉單結束、改跟 Excel：之前記的「來源→誰」作廢（刪這批時一起補回）
            identity.write_owner(c, None, c.owner_emp, c.owner_emp_for)   # 人沒變，只是 Excel 追上了
            c.department_override = None
            c.owner_excel = c.department_excel = None
            c.owner, c.department = x_owner, x_dept
            it.status, it.reason, it.conflict_batch_id = "synced", None, None
            db.add(AuditLog(username="系統", action="transfer_synced", target="vuln:%s" % k,
                            detail="資安 Excel 已改成 %s，之後跟著 Excel" % who(x_dept, x_owner)))
        elif excel in ((_n(it.excel_owner), _n(it.excel_department)),       # 目前的比對基準
                       (_n(it.origin_owner), _n(it.origin_department))):     # 轉單當下 Excel 寫的
            it.conflict_batch_id = it.conflict_owner = it.conflict_department = None
        else:
            it.conflict_batch_id = batch.id
            it.conflict_owner, it.conflict_department = x_owner, x_dept
    db.flush()


def forget_batch(db: Session, batch_id: int, was_latest: bool) -> None:
    """刪掉某批匯入時呼叫（同一個交易、不 commit）。標在那批上的「與 Excel 不一致」一律清掉
    （刪的是最新批時，呼叫端會跟回到最新的那批重新比對，該標的會重標）；再處理靠那批清掉指定值的轉單。"""
    for it in _latest_active(db).values():
        if it.conflict_batch_id == batch_id:
            it.conflict_batch_id = it.conflict_owner = it.conflict_department = None
    restore_synced(db, batch_id, was_latest)


def _latest_excel(db: Session, key: str) -> Optional[tuple]:
    """最新一批這筆弱點 Excel 寫的（負責人, 部門）；最新批沒有這筆＝None。"""
    lb = batchedit.latest_batch_id(db)
    for f in db.execute(select(Finding).where(Finding.batch_id == lb).order_by(Finding.id)).scalars():
        if cases.key_str(f) == key:
            owner, dept = _excel_values(db, f)
            return _n(owner), _n(dept)
    return None


def restore_synced(db: Session, batch_id: int, was_latest: bool) -> None:
    """靠某批才判成「Excel 已追上」、或在那批選了「改用 Excel」的轉單，刪那批時怎麼辦（不 commit）：
    刪最新批＝撤銷剛匯錯的 → 指定值補回去。
    刪舊批＝最新的資料沒變，只看最新批現在寫什麼：
      追上的：退回原值才補回；仍是新值就改記最新批；改成別的或那筆不見了就維持跟 Excel。
      改用 Excel 的（人選過的不推翻）：最新批還是當時那種 Excel 值就改記最新批（之後刪最新批才補得回），否則不再補回。
    之後又轉過單，或又有人指定了負責人／部門的，不動。"""
    lb = batchedit.latest_batch_id(db)
    for k, it in _latest_active(db).items():
        if it.status not in ("synced", "excel") or it.synced_batch_id != batch_id:
            continue
        c = cases_of(db, k)
        if c is None or c.owner_override or c.department_override:
            continue
        ov = it.synced_override or {}
        if not was_latest:
            now = _latest_excel(db, k)
            originals = ((_n(it.excel_owner), _n(it.excel_department)),
                         (_n(it.origin_owner), _n(it.origin_department)))
            if it.status == "excel":
                it.synced_batch_id = lb if now is not None and now not in originals else None
                continue
            if now is None or now not in originals:
                head = db.get(Transfer, it.transfer_id)
                target = (_n(ov.get("owner") or head.to_owner), _n(ov.get("department") or head.to_department))
                it.synced_batch_id = lb if now == target else None
                continue
        if "owner_emp" in ov:
            emp, emp_for = ov.get("owner_emp"), ov.get("owner_emp_for")
        else:   # 升版前存的：用轉單當時挑的員編
            head = db.get(Transfer, it.transfer_id)
            emp, emp_for = head.to_employee_id, names.owner_key(head.to_owner)
        c.owner_pins = ov.get("owner_pins") or c.owner_pins
        identity.write_owner(c, ov.get("owner"), emp, emp_for)
        c.department_override = ov.get("department")
        c.owner_excel, c.department_excel = ov.get("owner_excel"), ov.get("department_excel")
        c.owner = c.owner_override or c.owner
        c.department = c.department_override or c.department
        it.status, it.synced_batch_id, it.synced_override = "applied", None, None
        db.add(AuditLog(username="系統", action="transfer_restored", target="vuln:%s" % k,
                        detail="刪掉匯錯的匯入，恢復轉單第 %d 號指定的 %s" % (
                            it.transfer_id, who(c.department, c.owner))))
    db.flush()


def conflicts(db: Session, user, see_all: bool) -> list[dict]:
    """與 Excel 不一致、等人選的。最高管理員看全部；部門窗口看轉給自己部門的；其他人看不到。"""
    latest_id = batchedit.latest_batch_id(db)
    if latest_id is None:
        return []
    role = config.canon_role(getattr(user, "role", "") or "")
    dept = _n(getattr(user, "department", None))
    if not see_all and not (role == config.ROLE_DEPT_ADMIN and dept):
        return []
    out = []
    for it in _latest_active(db).values():
        if it.status != "applied" or it.conflict_batch_id != latest_id:
            continue
        c = cases_of(db, it.vuln_key)
        if c is None or not (c.owner_override or c.department_override):
            continue
        if not see_all and _n(c.department_override) != dept:
            continue
        out.append({"item_id": it.id, "vuln_key": it.vuln_key, "no": it.transfer_id, "host": it.host,
                    "name": it.name, "system": who(c.department_override, c.owner_override),
                    "excel": who(it.conflict_department, it.conflict_owner)})
    out.sort(key=lambda x: (x["no"], x["item_id"]))
    for n, x in enumerate(out, 1):
        x["seq"] = n
    return out


def resolve(db: Session, user, item_ids: list, choice: str, rows_by_key: dict,
            scope_ok: Callable[[Finding], bool], see_all: bool, ip: Optional[str]) -> dict:
    """choice：system＝維持轉單值（以現在的 Excel 當基準，不再提醒）／excel＝改用 Excel 的。"""
    if choice not in ("system", "excel"):
        raise ValueError("只能選「維持系統的」或「改用 Excel 的」")
    allowed = {x["item_id"]: x for x in conflicts(db, user, see_all)}
    uname = getattr(user, "username", None)
    done, failed = 0, []
    db.rollback()
    for n, item_id in enumerate(dict.fromkeys(item_ids)):
        batchedit.yield_to_others(n)
        x = allowed.get(item_id)
        if x is None:
            failed.append({"item_id": item_id, "error": "沒有這筆待確認，或沒有權限"})
            continue
        try:
            batchedit.lock_for_write(db)
            it = db.get(TransferItem, item_id)
            db.refresh(it)
            rows = rows_by_key.get(x["vuln_key"])
            lb_id = batchedit.latest_batch_id(db)
            if not rows or rows[0].batch_id != lb_id or it.status != "applied" or it.conflict_batch_id != lb_id:
                db.rollback()
                failed.append({"item_id": item_id, "error": "資料剛被改過，請重新整理"})
                continue
            for f in rows:
                db.refresh(f)
            if not all(scope_ok(f) for f in rows):
                db.rollback()
                failed.append({"item_id": item_id, "error": "沒有權限"})
                continue
            c = cases._get_or_create_case(db, rows[0])
            db.refresh(c)
            if choice == "excel":
                owner, dept = it.conflict_owner, it.conflict_department
                for f in rows:
                    cases.keep_src(db, f)
                    f.owner, f.department = owner, dept
                _remember(it, c, lb_id)
                c.owner_pins = None
                identity.write_owner(c, None)   # 放棄轉單：當時指定的那一位一起放掉
                c.department_override = None
                c.owner_excel = c.department_excel = None
                c.owner, c.department = owner, dept
                identity.reassign(db, rows)
                it.status = "excel"
                text = "改用 Excel 的 %s" % who(dept, owner)
            else:
                it.excel_owner, it.excel_department = it.conflict_owner, it.conflict_department
                text = "維持系統的 %s（Excel 寫 %s）" % (x["system"], x["excel"])
            it.conflict_batch_id = it.conflict_owner = it.conflict_department = None
            db.add(AuditLog(username=uname, action="transfer_resolve", target="vuln:%s" % x["vuln_key"],
                            detail="轉單第 %d 號與 Excel 不一致：%s" % (it.transfer_id, text), ip=ip))
            db.commit()
            done += 1
        except OperationalError:
            db.rollback()
            _log.exception("Excel 不一致處理失敗")
            failed.append({"item_id": item_id, "error": "資料庫忙碌，沒有處理"})
    return {"done": done, "failed": failed}


def transferred_after(db: Session, vuln_key: str, since: dt.datetime) -> bool:
    """since 之後這個弱點被轉過單（還沒收回）→ 批次修改的復原不能蓋它。"""
    return db.execute(select(TransferItem.id).join(Transfer, Transfer.id == TransferItem.transfer_id).where(
        TransferItem.vuln_key == vuln_key, TransferItem.status != "reverted",
        Transfer.at >= since).limit(1)).scalar() is not None


def progress_text(st: dict) -> str:
    v = st["status"]
    return logic.progress_display(v) if v in logic.PROGRESS_VALUES else "（無）"
