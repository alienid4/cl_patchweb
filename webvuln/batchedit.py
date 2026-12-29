"""批次修改的安全網（W24）：備註附加、套用前預檢用的指紋、逐筆記錄修改前的值、整批復原。

弱點一律用身分鍵 vuln_key（cases.key_str）對應，不用會隨匯入重生的 finding id。
紀錄不自動清除（保留多久要由使用者拍板）。
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import re
from typing import Callable, Optional

from sqlalchemy import select
from sqlalchemy.orm import Session

from . import cases, logic, query
from .models import Attachment, AuditLog, BatchEdit, BatchEditItem, Case, Finding

MAX_ITEMS = 1000

FIELD_LABEL = {"owner": "負責人", "department": "部門", "note": "追蹤備註",
               "target_date": "預計完成日", "progress": "處理進度"}

# 一組一起比、一起還原的欄位（Excel 原值不拿來比：重新匯入本來就會更新它，不算「有人又改過」）
GROUPS = {
    "owner": ("owner_override",),
    "department": ("department_override",),
    "note": ("track_note",),
    "target_date": ("target_date",),
    "progress": ("status", "status_changed_at", "confirm_by", "confirm_date", "confirm_basis"),
}

_DATE_PREFIX = re.compile(r"^\d{4}-\d{2}-\d{2}\s+")


def too_many_message(n: int) -> str:
    return "一次最多 %d 筆，這次選了 %d 筆；請分批處理，這次一筆都沒有改" % (MAX_ITEMS, n)


def merge_note(old: Optional[str], new: Optional[str], today: Optional[dt.date] = None) -> Optional[str]:
    """把 new 接在舊備註後面（另起一行、前面加日期）。同一段文字已經在裡面就不重複附加。"""
    old = (old or "").strip()
    new = (new or "").strip()
    if not new:
        return old or None

    def lines(text):
        return [_DATE_PREFIX.sub("", x.strip()) for x in text.splitlines() if x.strip()]
    have, add = lines(old), lines(new)
    if any(have[i:i + len(add)] == add for i in range(len(have) - len(add) + 1)):
        return old
    line = "%s %s" % ((today or dt.date.today()).isoformat(), new)
    return old + "\n" + line if old else line


def host_names(host: Optional[str]) -> list[str]:
    """算台數用：主機欄裡的 IP；沒有 IP 就用整串主機名。"""
    ips = re.findall(r"\d{1,3}(?:\.\d{1,3}){3}", host or "")
    return ips or ([host.strip()] if (host or "").strip() else [])


def _case(db: Session, key: str) -> Optional[Case]:
    return db.execute(select(Case).where(Case.vuln_key == key)
                      .execution_options(populate_existing=True)).scalars().first()


def state(db: Session, f: Finding) -> dict:
    """這筆目前所有可被批次改到的值（可存 JSON）。"""
    c = _case(db, cases.key_str(f))

    def iso(v):
        return v.isoformat() if v is not None else None
    return {
        "owner": f.owner, "department": f.department,
        "owner_override": c.owner_override if c else None,
        "department_override": c.department_override if c else None,
        "owner_excel": c.owner_excel if c else None,
        "department_excel": c.department_excel if c else None,
        "track_note": c.track_note if c else None,
        "target_date": iso(c.target_date) if c else None,
        "status": c.status if c else logic.PROGRESS_NONE,
        "status_changed_at": iso(c.status_changed_at) if c else None,
        "confirm_by": c.confirm_by if c else None,
        "confirm_date": iso(c.confirm_date) if c else None,
        "confirm_basis": c.confirm_basis if c else None,
    }


def sig(st: dict) -> str:
    """預檢時的指紋：套用時不一樣＝預檢後被別人改過。"""
    keep = {k: v for k, v in st.items() if k not in ("owner_excel", "department_excel")}
    return hashlib.sha1(json.dumps(keep, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()[:16]


def item_fields(fields: dict, before: dict, note_mode: str) -> dict:
    """這一筆實際要寫的欄位：附加模式的備註依該筆舊備註算出新值；附加空字串＝不改。"""
    out = dict(fields)
    if "note" in out and note_mode != "replace":
        if not (out["note"] or "").strip():
            del out["note"]
        else:
            out["note"] = merge_note(before["track_note"], out["note"])
    return out


def changes_between(before: dict, after: dict) -> list[dict]:
    """給人看的「原值 → 新值」。"""
    def show_progress(st):
        v = st["status"]
        text = logic.progress_display(v) if v in logic.PROGRESS_VALUES else "（無）"
        if v == logic.PROGRESS_SEC_CONFIRMED:
            text += "／%s／%s／%s" % (st["confirm_by"] or "", st["confirm_date"] or "", st["confirm_basis"] or "")
        return text
    out = []
    for label, get in (("負責人", lambda s: s["owner"]), ("部門", lambda s: s["department"]),
                       ("追蹤備註", lambda s: s["track_note"]), ("預計完成日", lambda s: s["target_date"]),
                       ("處理進度", show_progress)):
        a, b = get(before), get(after)
        if (a or "") != (b or ""):
            out.append({"label": label, "old": a or "（空白）", "new": b or "（空白）"})
    return out


def new_batch(db: Session, username: Optional[str], kind: str, summary: str) -> BatchEdit:
    b = BatchEdit(username=username, kind=kind, summary=summary, at=dt.datetime.now())
    db.add(b)
    db.flush()   # 取批次號；跟第一筆紀錄同一個交易進資料庫
    return b


def add_item(db: Session, batch: BatchEdit, f: Finding, before: Optional[dict], after: dict) -> None:
    db.add(BatchEditItem(batch_edit_id=batch.id, vuln_key=cases.key_str(f), host=query.display_host(f),
                         name=f.name or f.plugin_id, import_batch_id=f.batch_id,
                         before=before, after=after, status="applied"))


def _is_transferred(db: Session, item: BatchEditItem) -> bool:
    """已轉單的筆不能用批次復原，只能依 W26 收回。
    W26（整批轉單）尚未做，目前沒有「已轉單」狀態；W26 做的時候在這裡判斷。"""
    return False


def _status_text(total: int, reverted: int) -> str:
    if reverted == 0:
        return "未復原"
    return "已復原" if reverted >= total else "部分復原"


def batch_row(b: BatchEdit, items: list) -> dict:
    hosts: set = set()
    for it in items:
        hosts.update(host_names(it.host))
    reverted = sum(1 for it in items if it.status == "reverted")
    return {"no": b.id, "at": b.at.isoformat(timespec="seconds"), "username": b.username,
            "kind": "批次上傳佐證" if b.kind == "attach" else "批次改狀態", "summary": b.summary,
            "count": len(items), "hosts": len(hosts), "reverted": reverted,
            "status": _status_text(len(items), reverted),
            "reverted_at": b.reverted_at.isoformat(timespec="seconds") if b.reverted_at else None,
            "reverted_by": b.reverted_by}


def items_of(db: Session, batch_id: int) -> list[BatchEditItem]:
    return list(db.execute(select(BatchEditItem).where(BatchEditItem.batch_edit_id == batch_id)
                           .order_by(BatchEditItem.id)).scalars().all())


def list_batches(db: Session, username: Optional[str], all_users: bool) -> list[dict]:
    q = select(BatchEdit).order_by(BatchEdit.id.desc())
    if not all_users:
        q = q.where(BatchEdit.username == username)
    bs = list(db.execute(q).scalars().all())
    by: dict = {}
    ids = [b.id for b in bs]
    for n in range(0, len(ids), 500):
        for it in db.execute(select(BatchEditItem)
                             .where(BatchEditItem.batch_edit_id.in_(ids[n:n + 500]))).scalars().all():
            by.setdefault(it.batch_edit_id, []).append(it)
    return [batch_row(b, by.get(b.id, [])) for b in bs]


def detail(db: Session, b: BatchEdit) -> dict:
    items = items_of(db, b.id)
    out = []
    for n, it in enumerate(items, 1):
        if b.kind == "attach":
            chg = [{"label": "佐證文件", "old": "（無）", "new": (it.after or {}).get("orig_name") or ""}]
        else:
            chg = changes_between(it.before, it.after)
        out.append({"seq": n, "host": it.host, "name": it.name, "changes": chg,
                    "status": "已復原" if it.status == "reverted" else
                    ("沒復原：" + (it.reason or "")) if it.status == "kept" else "已套用"})
    return dict(batch_row(b, items), items=out)


def _parse_dt(v):
    return dt.datetime.fromisoformat(v) if v else None


def _parse_date(v):
    return dt.date.fromisoformat(v) if v else None


def _restore_person(c: Case, rows: list, field: str, before: dict, same_import: bool):
    """還原負責人／部門的系統指定值；沒有指定值時回到「目前這批 Excel 的原值」。回傳還原後的值。"""
    over, excel_col = field + "_override", field + "_excel"
    if getattr(c, over):
        excel = getattr(c, excel_col)   # 有指定值時，最新的 Excel 原值記在這欄
        if excel is None and same_import and not before[over]:
            excel = before[field]
    else:
        excel = getattr(rows[0], field)  # 沒有指定值時，最新一批上的值就是 Excel 原值
    value = before[over] or excel
    for f in rows:
        setattr(f, field, value)
    setattr(c, over, before[over])
    setattr(c, excel_col, excel)
    return value


def _restore_overlay(db: Session, item: BatchEditItem, rows: list, touched: list) -> dict:
    """把一筆改回批次修改前。回傳寫進操作紀錄的內容。"""
    before = item.before
    c = cases._get_or_create_case(db, rows[0])
    same = rows[0].batch_id == item.import_batch_id
    log: dict = {}
    if "owner" in touched:
        log["owner"] = _restore_person(c, rows, "owner", before, same)
    if "department" in touched:
        value = _restore_person(c, rows, "department", before, same)
        c.department = value
        log["department"] = value
    if "note" in touched:
        c.track_note = log["note"] = before["track_note"]
    if "target_date" in touched:
        c.target_date = _parse_date(before["target_date"])
        log["target_date"] = before["target_date"]
    if "progress" in touched:
        if c.status != before["status"]:
            log["progress"] = before["status"] if before["status"] in logic.PROGRESS_VALUES else ""
        c.status = before["status"]
        c.status_changed_at = _parse_dt(before["status_changed_at"]) or c.created_at or dt.datetime.now()
        c.confirm_by = before["confirm_by"]
        c.confirm_date = _parse_date(before["confirm_date"])
        c.confirm_basis = before["confirm_basis"]
        if before["confirm_by"]:
            log.update(confirm_by=before["confirm_by"], confirm_date=before["confirm_date"],
                       confirm_basis=before["confirm_basis"])
    return log


def undo(db: Session, b: BatchEdit, username: Optional[str], rows_by_key: dict,
         scope_ok: Callable[[Finding], bool], ip: Optional[str]) -> dict:
    """整批復原。之後又被改過、沒權限、已不在最新一批的不動，列出來由人處理；逐筆一個交易（含稽核）。"""
    reverted, kept = 0, []
    for item in items_of(db, b.id):
        if item.status == "reverted":
            continue
        rows = rows_by_key.get(item.vuln_key)
        att, touched, why = None, [], None
        if not rows:
            why = "已不在最新一批資料裡"
        elif not scope_ok(rows[0]):
            why = "沒有權限"
        elif _is_transferred(db, item):
            why = "已轉單，要用轉單收回"
        elif b.kind == "attach":
            after = item.after or {}
            att = db.get(Attachment, after.get("attachment_id"))
            # 編號會被資料庫重複使用，檔案與時間也要對得上才是當初那一筆
            if (att is None or att.vuln_key != item.vuln_key or att.stored_name != after.get("stored_name")
                    or att.uploaded_at.isoformat() != after.get("uploaded_at")):
                why = "這份佐證已經被刪除"
        else:
            now_st = state(db, rows[0])
            touched = [g for g, keys in GROUPS.items() if any(item.before[k] != item.after[k] for k in keys)]
            changed = [FIELD_LABEL[g] for g in touched if any(now_st[k] != item.after[k] for k in GROUPS[g])]
            if changed:
                why = "之後又被改過（%s）" % "、".join(changed)
        if why:
            item.status, item.reason = "kept", why
            kept.append({"host": item.host, "name": item.name, "reason": why})
            db.commit()
            continue
        if b.kind == "attach":
            log_name = att.orig_name
            db.delete(att)   # 只解除關聯，實體檔保留
            db.add(AuditLog(username=username, action="attach_del", target="vuln:%s" % item.vuln_key,
                            detail="復原批次修改第 %d 號：解除 %s（檔案保留）" % (b.id, log_name), ip=ip))
        else:
            log = _restore_overlay(db, item, rows, touched)
            log["batch_undo"] = b.id
            db.add(AuditLog(username=username, action="set_overlay", target="vuln:%s" % item.vuln_key,
                            detail=str(log), ip=ip))
        item.status, item.reason = "reverted", None
        reverted += 1
        db.commit()
    b.reverted_at, b.reverted_by = dt.datetime.now(), username
    db.add(AuditLog(username=username, action="bulk_undo", target="batch:%d" % b.id,
                    detail="復原批次修改第 %d 號：復原 %d 筆、沒復原 %d 筆" % (b.id, reverted, len(kept)), ip=ip))
    db.commit()
    return {"no": b.id, "reverted": reverted, "kept": kept}
