"""批次修改的安全網（W24）：備註附加、套用前預檢用的指紋、逐筆記錄修改前的值、整批復原。

弱點一律用身分鍵 vuln_key（cases.key_str）對應，不用會隨匯入重生的 finding id。
紀錄不自動清除（保留多久要由使用者拍板）。
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import logging
import re
import time
from typing import Callable, Optional

from sqlalchemy import select, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from . import cases, identity, logic, query
from .models import Attachment, AuditLog, BatchEdit, BatchEditItem, Case, Finding, ImportBatch, SheetColumns

MAX_ITEMS = 1000
# 批次套用／復原每筆都要拿寫入鎖；連續搶鎖時，別人的單筆存檔會等到逾時（database is locked）。
YIELD_EVERY = 50       # 每處理這麼多筆（都已 commit、手上沒有鎖）
YIELD_SECONDS = 0.1    # 就停這麼久（秒），讓排隊中的寫入插進來

FIELD_LABEL = {"owner": "負責人", "department": "部門", "note": "追蹤備註",
               "target_date": "預計完成日", "progress": "處理進度"}

REASSIGN_GROUPS = ("owner", "department")   # 還原這兩組＝改派，要有改派權
UNDONE_KEY = "_undone"   # item.after 裡記「上次復原已經還原過的組」：再按一次時不重比、不重做

# 一組一起比、一起還原的欄位（Excel 原值不拿來比：重新匯入本來就會更新它，不算「有人又改過」）
GROUPS = {
    "owner": ("owner_override", "owner_emp", "owner_emp_for"),
    "department": ("department_override",),
    "note": ("track_note",),
    "target_date": ("target_date",),
    "progress": ("status", "status_changed_at", "confirm_by", "confirm_date", "confirm_basis"),
}

_DATE_PREFIX = re.compile(r"^\d{4}-\d{2}-\d{2}\s+")


def too_many_message(n: int) -> str:
    return "一次最多 %d 筆，這次選了 %d 筆；請分批處理，這次一筆都沒有改" % (MAX_ITEMS, n)


def merge_note(old: Optional[str], new: Optional[str], today: Optional[dt.date] = None) -> Optional[str]:
    """把 new 接在舊備註後面（另起一行、前面加日期）。同一段文字已經在裡面就不重複附加。
    使用者自己打的日期是內容的一部分：「12/28 已送資安」跟「12/20 已送資安」是兩段。"""
    old = (old or "").strip()
    new = (new or "").strip()
    if not new:
        return old or None

    def lines(s):
        return [x.strip() for x in s.splitlines() if x.strip()]
    have, add = lines(old), lines(new)

    def same(h, a):   # 一模一樣，或舊行去掉系統加的那個日期後一樣
        return h == a or _DATE_PREFIX.sub("", h, count=1) == a
    if any(all(same(have[i + j], a) for j, a in enumerate(add)) for i in range(len(have) - len(add) + 1)):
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


_UNSET = object()


def state(db: Session, f: Finding, case=_UNSET) -> dict:
    """這筆目前所有可被批次改到的值（可存 JSON）。case：呼叫端已經一次讀好就直接給。"""
    c = _case(db, cases.key_str(f)) if case is _UNSET else case

    def iso(v):
        return v.isoformat() if v is not None else None
    return {
        "owner": f.owner, "department": f.department,
        "owner_override": c.owner_override if c else None,
        "department_override": c.department_override if c else None,
        "owner_excel": c.owner_excel if c else None,
        "department_excel": c.department_excel if c else None,
        "owner_emp": c.owner_emp if c else None, "owner_emp_for": c.owner_emp_for if c else None,
        "owner_pins": c.owner_pins if c else None,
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
    keep = {k: v for k, v in st.items() if k not in ("owner_excel", "department_excel", "owner_pins")}   # 記憶不是畫面上的值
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


def simulate(db: Session, f: Finding, before: dict, fields: dict, person=None) -> dict:
    """預檢用：照 cases.set_overlay 的規則算出「套用後」的值，完全不寫資料庫（不鎖住別人）。
    欄位不合格丟 ValueError（同 set_overlay）。改了 set_overlay 的規則，這裡要一起改（有測試比對兩邊）。"""
    after = dict(before)
    evidence, prog = None, None
    if "progress" in fields:
        prog = (fields["progress"] or "").strip()
        if prog and prog not in logic.PROGRESS_VALUES:
            raise ValueError("處理進度不認得：%s" % prog)
        evidence = (cases._check_evidence(db, f, fields) if prog == logic.PROGRESS_SEC_CONFIRMED
                    else (None, None, None))
    for name in ("owner", "department"):
        if name not in fields:
            continue
        value = (fields[name] or "").strip() or None
        over, excel = name + "_override", name + "_excel"
        if value:
            if not before[over]:
                after[excel] = cases.src_of(db, f)[name]
            after[name] = value
        elif before[over]:
            after[name] = cases.src_of(db, f)[name]
        after[over] = value
        if name == "owner":   # 員編怎麼變跟套用時同一套
            after["owner_emp"], after["owner_emp_for"] = identity.next_emp(
                (before["owner_emp"], before["owner_emp_for"]), value, before["owner"], person)
    if "note" in fields:
        after["track_note"] = (fields["note"] or "").strip() or None
    if "target_date" in fields:
        d = logic.parse_iso_date(fields["target_date"])
        after["target_date"] = d.isoformat() if d else None
    if "progress" in fields:
        if prog != (before["status"] or "") or before["status_changed_at"] is None:
            after["status_changed_at"] = "套用當下"
        after["status"] = prog
        by, date, basis = evidence
        after.update(confirm_by=by, confirm_date=date.isoformat() if date else None, confirm_basis=basis)
    return after


def note_commit(progress: Optional[dict], fid: int, changed, batch_no: Optional[int] = None,
                transfer_no: Optional[int] = None) -> None:
    """逐筆寫入的迴圈每 commit 成功一筆就記一次（W25-F5）：中途出錯時呼叫端才知道實際寫了什麼。
    progress 是呼叫端給的共用 dict；不給就什麼都不做。"""
    if progress is None:
        return
    progress.setdefault("done_ids", []).append(fid)
    progress["changed"] = progress.get("changed", 0) + int(changed)
    if batch_no is not None:
        progress["batch_no"] = batch_no
    if transfer_no is not None and transfer_no not in progress.setdefault("transfer_nos", []):
        progress["transfer_nos"].append(transfer_no)


def yield_to_others(done: int) -> None:
    """done：已經處理完幾筆。只能在上一筆 commit／rollback 之後呼叫。"""
    if done and done % YIELD_EVERY == 0:
        time.sleep(YIELD_SECONDS)


def lock_for_write(db: Session) -> None:
    """先拿寫入鎖再重讀、比對、寫入，中間不會被別人插隊；呼叫端一筆一個交易、馬上 commit。"""
    db.execute(text("UPDATE case_overlay SET id=id WHERE 0"))


def latest_batch_id(db: Session):
    return db.execute(select(ImportBatch.id).where(ImportBatch.is_latest.is_(True))).scalar()


def _emp_change(before: dict, after: dict, full_emp: bool) -> Optional[dict]:
    """同名換人只有員編會變，要列出來；非最高管理員比照名錄搜尋遮罩，遮完分不出來就只講有換。"""
    from .directory import _mask
    a, b = before.get("owner_emp") or "", after.get("owner_emp") or ""
    if a == b:
        return None
    old, new = _mask(a, full_emp), _mask(b, full_emp)
    if not full_emp and ((a and not old) or (b and not new) or old == new):
        old = "（已指定）" if a else ""
        new = "" if not b else "（已指定）" if not a else \
            "（同名另一位）" if before.get("owner") == after.get("owner") else "（另一位）"
    return {"label": "負責人員編", "old": old or "（空白）", "new": new or "（空白）"}


def changes_between(before: dict, after: dict, full_emp: bool = False) -> list[dict]:
    """給人看的「原值 → 新值」。full_emp＝看得到完整員編（只有最高管理員）。"""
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
    emp = _emp_change(before, after, full_emp)
    if emp:
        out.insert(sum(1 for c in out if c["label"] in ("負責人", "部門")), emp)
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
    """批次修改之後又轉過單（還沒收回）的筆不能用批次復原，只能依轉單收回（W26）。"""
    from . import transfers
    head = db.get(BatchEdit, item.batch_edit_id)
    return head is not None and transfers.transferred_after(db, item.vuln_key, head.at)


def _partly(item: BatchEditItem) -> bool:
    """只復原了一部分：還沒整筆復原，但有幾組欄位已經還原（記在 after 的 _undone）。"""
    return item.status != "reverted" and bool((item.after or {}).get(UNDONE_KEY))


def _status_text(total: int, reverted: int, partly: int = 0) -> str:
    if reverted == 0 and partly == 0:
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
            "status": _status_text(len(items), reverted, sum(1 for it in items if _partly(it))),
            "reverted_at": b.reverted_at.isoformat(timespec="seconds") if b.reverted_at else None,
            "reverted_by": b.reverted_by}


def items_of(db: Session, batch_id: int) -> list[BatchEditItem]:
    return list(db.execute(select(BatchEditItem).where(BatchEditItem.batch_edit_id == batch_id)
                           .order_by(BatchEditItem.id)).scalars().all())


def list_batches(db: Session, username: Optional[str], all_users: bool) -> list[dict]:
    q = select(BatchEdit).order_by(BatchEdit.id.desc())
    if not all_users and not username:   # 沒有帳號名就沒有「本人的」紀錄（免登入期間的紀錄帳號是空的）
        return []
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


def detail(db: Session, b: BatchEdit, full_emp: bool = False) -> dict:
    items = items_of(db, b.id)
    out = []
    for n, it in enumerate(items, 1):
        if b.kind == "attach":
            chg = [{"label": "佐證文件", "old": "（無）", "new": (it.after or {}).get("orig_name") or ""}]
        else:
            chg = changes_between(it.before, it.after, full_emp)
        out.append({"seq": n, "host": it.host, "name": it.name, "changes": chg,
                    "status": "已復原" if it.status == "reverted" else
                    (("部分復原：" if _partly(it) else "沒復原：") + (it.reason or "")) if it.status == "kept" else "已套用"})
    return dict(batch_row(b, items), items=out)


def _parse_dt(v):
    return dt.datetime.fromisoformat(v) if v else None


def _parse_date(v):
    return dt.date.fromisoformat(v) if v else None


# 跟前端同一套（config/profiles.js 的別名、sheets.js resolveField／buildRecords）
_UNIT_ALIASES = ("負責單位", "部門")
_OWNER_ALIASES = ("負責人", "負責人員")
_DASH = re.compile("[-\u2013\u2014\uff0d]")
_ZERO_WIDTH = re.compile("[\u200b-\u200f\u2060\ufeff]")


def _cell(v) -> str:
    if v is None:
        return ""
    if isinstance(v, float) and v.is_integer():
        v = int(v)
    return _ZERO_WIDTH.sub("", str(v)).replace("\u3000", " ").strip()


def _column(columns: list, aliases) -> Optional[str]:
    heads = [(h, query._nk(h)) for h in columns if _cell(h)]
    for test in (str.__eq__, str.startswith):
        for a in aliases:
            for h, k in heads:
                if test(k, query._nk(a)):
                    return h
    return None


def excel_person(db: Session, f: Finding) -> Optional[dict]:
    """這一列在 Excel 裡原本寫的負責人／部門（從整列原始資料取，不受系統指定值影響）。
    沒有原始資料＝None。認不出的那一欄不放進結果（呼叫端保留原值，不可當成 Excel 寫空白）。"""
    raw = f.raw or {}
    if not raw:
        return None
    columns = db.execute(select(SheetColumns.columns).where(
        SheetColumns.batch_id == f.batch_id, SheetColumns.sheet_key == f.sheet_key)).scalars().first()
    columns = columns or list(raw)
    unit_col, owner_col = _column(columns, _UNIT_ALIASES), _column(columns, _OWNER_ALIASES)
    if unit_col is None and owner_col is None:
        return {}
    unit = _cell(raw.get(unit_col)) if unit_col else ""
    owner = _cell(raw.get(owner_col)) if owner_col else ""
    if owner_col is None:   # 「部門-人名」寫在同一格
        m = _DASH.search(unit)
        if m:
            unit, owner = unit[:m.start()].strip(), re.sub("[（(].*$", "", unit[m.start() + 1:]).strip()
    out = {}
    if unit_col:
        out["department"] = unit or None
    # 有部門欄、沒有負責人欄的表就是單格「部門-人名」：沒有「-」＝Excel 沒寫負責人
    out["owner"] = owner if owner and owner != "(未指定)" else None
    return out


def _restore_person(db: Session, c: Case, rows: list, field: str, before: dict):
    """還原負責人／部門的系統指定值；沒有指定值時回到「最新一批那一列 Excel 寫的值」。回傳還原後的值。"""
    over = field + "_override"
    originals = [cases.keep_src(db, f)[field] for f in rows]
    for f, excel in zip(rows, originals):
        setattr(f, field, before[over] or excel)
    setattr(c, field + "_excel", originals[0])
    if field == "owner":   # 指定的是哪一位（員編）一起還原
        identity.write_owner(c, before[over], before.get("owner_emp"), before.get("owner_emp_for"))
        identity.reassign(db, rows)
    else:
        c.department_override = before[over]
    return before[over] or originals[0]


def _pins_changed(item: BatchEditItem) -> dict:
    """這筆批次修改動到的記憶：{來源鍵: (改之前, 改之後)}。"""
    a, b = item.before.get("owner_pins") or {}, item.after.get("owner_pins") or {}
    return {s: (a.get(s), b.get(s)) for s in set(a) | set(b) if a.get(s) != b.get(s)}


def _restore_pins(c: Case, item: BatchEditItem) -> None:
    """只還原這次批次修改教給系統的那幾筆記憶；別的（之後匯入或別人改的）不動。"""
    changed = _pins_changed(item)
    if not changed:
        return
    pins = dict(c.owner_pins or {})
    for s, (old, _new) in changed.items():
        if old is None:
            pins.pop(s, None)
        else:
            pins[s] = old
    c.owner_pins = pins if pins or item.before.get("owner_pins") is not None else None


def _restore_overlay(db: Session, item: BatchEditItem, rows: list, touched: list) -> dict:
    """把一筆改回批次修改前。回傳寫進操作紀錄的內容。"""
    before = item.before
    c = cases._get_or_create_case(db, rows[0])
    log: dict = {}
    if "owner" in touched:
        log["owner"] = _restore_person(db, c, rows, "owner", before)
        _restore_pins(c, item)
    if "department" in touched:
        value = _restore_person(db, c, rows, "department", before)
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
         scope_ok: Callable[[Finding], bool], ip: Optional[str],
         may_reassign: bool = False, reassign_denied: str = "沒有權限",
         recheck: Optional[Callable[[], Optional[bool]]] = None) -> dict:
    """整批復原。之後又被改過、沒權限、已不在最新一批的不動，列出來由人處理；逐筆一個交易（含稽核）。
    同一弱點有多列時，每一列都要在權限內。資料庫忙碌就停下，回報做到哪（partial）。
    給了 recheck 就以它為準：每筆拿到寫入鎖後問一次，None＝呼叫的人已停用或不能再動這個批次（剩下的全部不動、不改紀錄狀態）；
    True／False＝現在有沒有改派權。沒有時負責人／部門不還原、該筆列為沒復原，其他欄位照常還原。"""
    batch_id, kind = b.id, b.kind
    todo = [(it.id, it.vuln_key, it.host, it.name) for it in items_of(db, batch_id) if it.status != "reverted"]
    lb_id = latest_batch_id(db)
    # 迴圈前結束查詢用的交易：之後每一筆都是「拿寫入鎖 → 重讀 → 寫 → commit」，鎖之前不碰 ORM 屬性
    db.rollback()
    reverted, kept = 0, []
    partly = 0   # kept 裡面有幾筆是其他欄位已經還原的
    stopped = 0
    for done, (item_id, key, host, name) in enumerate(todo):
        yield_to_others(done)
        try:
            lock_for_write(db)
            item = db.get(BatchEditItem, item_id)
            db.refresh(item)
            if item.status == "reverted":   # 另一個復原剛做完這筆：不改它的紀錄
                db.commit()
                continue
            if recheck is not None:
                may_reassign = recheck()
            if may_reassign is None:
                db.rollback()
                kept += [{"host": h, "name": n, "reason": "沒有權限"} for _i, _k, h, n in todo[done:]]
                break
            rows = rows_by_key.get(key)
            att, touched, denied, why = None, [], [], None
            moved = []
            if not rows or latest_batch_id(db) != lb_id:
                why = "已不在最新一批資料裡"
            else:
                for f in rows:
                    db.refresh(f)
                if not all(scope_ok(f) for f in rows):
                    why = "沒有權限"
                elif _is_transferred(db, item):
                    why = "已轉單，要用轉單收回"
                elif kind == "attach":
                    after = item.after or {}
                    att = db.get(Attachment, after.get("attachment_id"))
                    # 編號會被資料庫重複使用，檔案與時間也要對得上才是當初那一筆
                    if (att is None or att.vuln_key != item.vuln_key or att.stored_name != after.get("stored_name")
                            or att.uploaded_at.isoformat() != after.get("uploaded_at")):
                        why = "這份佐證已經被刪除"
                else:
                    now_st = state(db, rows[0])
                    undone = item.after.get(UNDONE_KEY) or []
                    touched = [g for g, keys in GROUPS.items()
                               if g not in undone and any(item.before.get(k) != item.after.get(k) for k in keys)]
                    # 之後匯入依記憶換過負責人／部門（W32-E）＝不算人改過：現值不動，只把這次教的記憶拿掉
                    wrote = _pins_changed(item)
                    follow = bool(wrote and lb_id != item.import_batch_id
                                  and all((now_st["owner_pins"] or {}).get(s) == new for s, (_o, new) in wrote.items()))
                    moved = [g for g in REASSIGN_GROUPS if follow and g in touched
                             and now_st[g + "_override"] != item.after.get(g + "_override")]
                    touched = [g for g in touched if g not in moved]
                    changed = [FIELD_LABEL[g] for g in touched
                               if any(k in item.after and now_st[k] != item.after[k] for k in GROUPS[g])]
                    if changed:
                        why = "之後又被改過（%s）" % "、".join(changed)
                    elif not may_reassign:
                        denied = [g for g in touched if g in REASSIGN_GROUPS]
                        touched = [g for g in touched if g not in REASSIGN_GROUPS]
                        denied = moved + denied   # 記憶也是改派的一部分：沒有改派權就留著，之後有權的人再按一次
                        if denied and not touched:
                            why = reassign_denied
            if why:
                item.status, item.reason = "kept", why
                partly += _partly(item)
                db.commit()
                kept.append({"host": host, "name": name, "reason": why})
                continue
            if kind != "attach" and moved and may_reassign:
                _restore_pins(cases._get_or_create_case(db, rows[0]), item)
            if kind == "attach":
                log_name = att.orig_name
                db.delete(att)   # 只解除關聯，實體檔保留
                db.add(AuditLog(username=username, action="attach_del", target="vuln:%s" % key,
                                detail="復原批次修改第 %d 號：解除 %s（檔案保留）" % (batch_id, log_name), ip=ip))
            else:
                log = _restore_overlay(db, item, rows, touched)
                log["batch_undo"] = batch_id
                db.add(AuditLog(username=username, action="set_overlay", target="vuln:%s" % key,
                                detail=str(log), ip=ip))
            if denied:   # 只還原了一部分：仍算沒復原，之後有改派權的人再按一次才收得回負責人／部門
                item.status, item.reason = "kept", reassign_denied
                item.after = dict(item.after, **{UNDONE_KEY: (item.after.get(UNDONE_KEY) or []) + touched})
                db.commit()
                partly += 1
                kept.append({"host": host, "name": name, "reason": reassign_denied})
                continue
            item.status, item.reason = "reverted", None
            db.commit()
            reverted += 1
        except OperationalError:
            db.rollback()
            logging.getLogger(__name__).exception("批次復原中途停止")
            stopped = len(todo) - done
            break
    out = {"no": batch_id, "reverted": reverted, "kept": kept}
    if partly:   # 部分復原筆數（含在 kept 裡）；下面的 partial（布林）是「中途停止」，兩回事
        out["partial_count"] = partly
    if stopped:
        out["partial"] = True
        out["message"] = ("部分復原：已復原 %d 筆，還有 %d 筆沒做到，稍後再按一次「整批復原」" % (reverted, stopped)
                          if reverted else "資料庫忙碌，這次沒有復原任何一筆，請稍後再試")
    if not reverted and not kept:   # 這次什麼都沒做（早就復原完、或別人剛做完）：表頭與稽核都不動
        return out
    detail = "復原批次修改第 %d 號：復原 %d 筆、沒復原 %d 筆" % (batch_id, reverted, len(kept))
    if stopped:
        detail += " partial=%d" % stopped
    try:   # 只寫一次；寫不進去也要把做到哪回給使用者
        lock_for_write(db)   # 跟迴圈裡一樣：先拿寫入鎖，再讀、再寫
        if reverted:         # 一筆都沒復原回去就不蓋復原時間與復原人，只留稽核
            head = db.get(BatchEdit, batch_id)
            db.refresh(head)
            head.reverted_at, head.reverted_by = dt.datetime.now(), username
        db.add(AuditLog(username=username, action="bulk_undo", target="batch:%d" % batch_id, detail=detail, ip=ip))
        db.commit()
    except OperationalError:
        db.rollback()
        logging.getLogger(__name__).exception("批次復原總稽核寫入失敗：%s", detail)
    return out
