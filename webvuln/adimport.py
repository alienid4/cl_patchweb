"""匯入 AD 名單（V2.111）：讓從沒登入過的負責人也收得到每週催辦信（不掉球）。

來源：Super Admin 上傳 AD 匯出檔（CSV／xlsx），瀏覽器只挑需要的 7 欄送上來：
  employeeID, SamAccountName, DisplayName, mail, department, manager, Enabled
電話／分機一律不送、不存（這裡也只讀這 7 欄，其餘鍵直接丟掉）。

規則：
  · 中文名＝DisplayName 開頭的中文字（「簡美雪 MIYUKI」→ 簡美雪；「黃昱森」→ 黃昱森）
  · 停用（Enabled=FALSE）、沒員編、沒信箱的列不拿來對（多半是服務帳號）
  · 最新快照的每個負責人名：剛好 1 人 → 寫入／更新帳號信箱（沒帳號就建「只收信」帳號 mail:<名>，不能登入）；
    同名多人 → 不指派，列「同名待確認」讓管理者挑；0 人 → 「查無」（催辦信照舊轉部門窗口）
  · 已有員編的帳號：AD 信箱變了就更新；AD 已停用或名單裡查無此員編 → 清掉自動帶入的信箱並記原因（不寄給離職的人）
  · 主管：manager DN 的 CN 中文名 → 在名單裡找唯一、啟用、有信箱的人 → 存主管名＋信箱（升級副本優先用）
  · 「帳號與權限」手填的信箱（email_source=manual）不被覆蓋，只在報告註明
"""
from __future__ import annotations

import datetime as dt
import re
from typing import Any, Optional

from sqlalchemy import select
from sqlalchemy.orm import Session

from . import appsettings, config, query
from .models import User

REPORT_KEY = "ad_import_last"
FIELDS = ("employeeID", "SamAccountName", "DisplayName", "mail", "department", "manager", "Enabled")
SKIP_LABEL = {"disabled": "AD 已停用", "no_employee_id": "沒有員編（多半是服務帳號）", "no_mail": "沒有信箱",
              "no_name": "顯示名開頭不是中文名（不拿來對負責人）", "duplicate": "員編重複（取第一列）"}
SRC_IMPORT = "ad_import"
SRC_MANUAL = "manual"
# 名單裡「查無此員編」要清的帳號太多（可能上傳的是部分名單）→ 不清、只告警
MISSING_CLEAR_MAX_RATIO = 0.3
MISSING_CLEAR_MIN = 5

_CJK = r"㐀-䶿一-鿿豈-﫿"
_NAME_RE = re.compile(r"^[\s　]*([%s][%s·．・]*)" % (_CJK, _CJK))
_CN_RE = re.compile(r"(?:^|,)\s*CN=((?:\\.|[^,\\])*)", re.IGNORECASE)


def _s(v: Any) -> str:
    """欄值 → 去頭尾空白的字串；Excel 數字員編 1000123.0 → '1000123'。"""
    if v is None:
        return ""
    if isinstance(v, bool):
        return "TRUE" if v else "FALSE"
    if isinstance(v, float) and v.is_integer():
        v = int(v)
    return str(v).replace("﻿", "").strip().strip("　").strip()


def chinese_name(display_name: Any) -> str:
    """DisplayName 開頭的中文名：遇到空白（含全形）或英數字就停。沒有中文開頭 → 空字串。"""
    m = _NAME_RE.match(_s(display_name))
    return m.group(1) if m else ""


def owner_key(name: Any) -> str:
    """負責人名的比對鍵：去掉所有空白（含全形）。"""
    return re.sub(r"[\s　]+", "", _s(name))


def manager_cn(dn: Any) -> str:
    """manager DN 的 CN 值（'CN=鄭建弘,OU=…' → 鄭建弘；處理 \\, 跳脫）。"""
    m = _CN_RE.search(_s(dn))
    if not m:
        return ""
    return re.sub(r"\\(.)", r"\1", m.group(1)).strip()


def is_enabled(v: Any) -> bool:
    """Enabled 欄：明確 FALSE／0／否／停用 才算停用；空白當啟用（AD 匯出一定有這欄）。"""
    t = _s(v).lower()
    return t not in ("false", "0", "no", "n", "否", "停用", "disabled")


def _person(r: dict) -> dict:
    return {"employee_id": _s(r.get("employeeID")), "sam": _s(r.get("SamAccountName")),
            "display_name": _s(r.get("DisplayName")), "name": chinese_name(r.get("DisplayName")),
            "mail": _s(r.get("mail")), "department": _s(r.get("department")),
            "manager_cn": chinese_name(manager_cn(r.get("manager"))) or manager_cn(r.get("manager"))}


def build_index(rows: list) -> dict:
    """整理名單：有效人員（啟用＋有員編＋有信箱）、停用者、各種略過數、中文名 → 候選人。"""
    skipped = {"disabled": 0, "no_employee_id": 0, "no_mail": 0, "no_name": 0, "duplicate": 0}
    valid: list[dict] = []
    by_emp: dict[str, dict] = {}
    disabled_emp: dict[str, dict] = {}
    login_map: dict[str, dict] = {}       # 員編／SamAccountName（小寫）→ 有效人員：對既有 AD 登入帳號
    disabled_login: dict[str, dict] = {}
    skipped_rows: list[dict] = []         # 略過的列（只回給這次畫面看，不存進報告）

    def _skip(reason, p):
        skipped[reason] += 1
        if len(skipped_rows) < 5000:
            skipped_rows.append({"reason": SKIP_LABEL[reason], "employee_id": p["employee_id"], "sam": p["sam"],
                                 "display_name": p["display_name"]})
    for raw in rows or []:
        r = {k: (raw.get(k) if isinstance(raw, dict) else getattr(raw, k, None)) for k in FIELDS}
        p = _person(r)
        if not is_enabled(r.get("Enabled")):
            _skip("disabled", p)
            if p["employee_id"]:
                disabled_emp[p["employee_id"]] = p
            for k in (p["employee_id"], p["sam"]):
                if k:
                    disabled_login[k.lower()] = p
            continue
        if not p["employee_id"]:
            _skip("no_employee_id", p)
            continue
        if not p["mail"]:
            _skip("no_mail", p)
            continue
        if p["employee_id"] in by_emp:
            _skip("duplicate", p)
            continue
        by_emp[p["employee_id"]] = p
        for k in (p["employee_id"], p["sam"]):
            if k:
                login_map[k.lower()] = p
        if not p["name"]:
            _skip("no_name", p)
            continue
        valid.append(p)
    by_name: dict[str, list] = {}
    for p in valid:
        lst = by_name.setdefault(p["name"], [])
        # 同一人兩個帳號（同信箱）算一個候選人
        if not any(c["mail"].lower() == p["mail"].lower() for c in lst):
            lst.append(p)
    # 員編同時出現在有效與停用列 → 以有效為準
    for e in list(disabled_emp):
        if e in by_emp:
            disabled_emp.pop(e)
    for k in list(disabled_login):
        if k in login_map:
            disabled_login.pop(k)
    return {"rows": len(rows or []), "valid": len(by_emp), "skipped": skipped, "by_name": by_name,
            "by_emp": by_emp, "disabled_emp": disabled_emp, "login_map": login_map,
            "disabled_login": disabled_login, "skipped_rows": skipped_rows}


def resolve_manager(idx: dict, p: dict) -> dict:
    """主管：CN 中文名 → 名單裡唯一、啟用、有信箱的人。回 {manager_cn, name, email, status, candidates}。"""
    cn = p.get("manager_cn") or ""
    out = {"manager_cn": cn, "name": "", "email": "", "status": "", "candidates": []}
    if not cn:
        out["status"] = "AD 沒填主管"
        return out
    cands = [c for c in idx["by_name"].get(owner_key(cn), []) if c["employee_id"] != p.get("employee_id")]
    if len(cands) == 1:
        out.update(name=cands[0]["name"], email=cands[0]["mail"], status="已對上")
    elif not cands:
        out["status"] = "名單裡查無主管（可能已停用或沒信箱）"
    else:
        out["status"] = "主管同名 %d 人，未指定" % len(cands)
        out["candidates"] = [{"employee_id": c["employee_id"], "department": c["department"], "mail": c["mail"]}
                             for c in cands]
    return out


def _cand_view(idx: dict, p: dict) -> dict:
    mg = resolve_manager(idx, p)
    return {"employee_id": p["employee_id"], "display_name": p["display_name"], "department": p["department"],
            "mail": p["mail"], "manager_name": mg["name"], "manager_email": mg["email"],
            "manager_status": mg["status"], "manager_cn": mg["manager_cn"]}


def _users_by_name(db: Session, name: str) -> list[User]:
    return [u for u in db.execute(select(User).where(User.display_name == name)).scalars().all()]


def _apply(db: Session, name: str, cand: dict, now: dt.datetime, user: Optional[User] = None) -> tuple[User, str]:
    """把一位 AD 人員套到負責人帳號：回 (User, 動作說明)。cand＝_cand_view 的格式。"""
    us = [user] if user is not None else _users_by_name(db, name)
    u = next((x for x in us if x.is_active), None) or (us[0] if us else None)
    action = ""
    if u is None:
        uname = "mail:" + name
        u = db.execute(select(User).where(User.username == uname)).scalars().first()
        if u is None:
            u = User(username=uname, password_hash=None, display_name=name, role=config.ROLE_USER, is_active=True)
            db.add(u)
            action = "新建只收信帳號"
    mail = cand["mail"]
    if (u.email_source == SRC_MANUAL) and (u.email or "").strip() and (u.email or "").strip().lower() != mail.lower():
        action = action or "保留手填信箱（AD 是 %s）" % mail
    elif (u.email or "").strip().lower() != mail.lower():
        action = action or ("更新信箱（原 %s）" % u.email if u.email else "補上信箱")
        u.email = mail
        u.email_source = SRC_IMPORT
    else:
        action = action or "不變"
        if not u.email_source:
            u.email_source = SRC_IMPORT
    u.email_note = None
    u.employee_id = cand["employee_id"]
    u.ad_department = cand.get("department") or None
    u.manager_name = cand.get("manager_name") or None
    u.manager_email = cand.get("manager_email") or None
    u.email_checked_at = now
    return u, action


def _matched_row(name: str, cand: dict, action: str, via: str) -> dict:
    return {"name": name, "employee_id": cand["employee_id"], "mail": cand["mail"],
            "department": cand.get("department") or "", "manager_name": cand.get("manager_name") or "",
            "manager_email": cand.get("manager_email") or "", "manager_status": cand.get("manager_status") or "",
            "action": action, "via": via}


def _clear(u: User, reason: str, now: dt.datetime) -> str:
    old = u.email or ""
    u.email = None
    u.email_source = None
    u.manager_name = None
    u.manager_email = None
    u.email_note = reason
    u.email_checked_at = now
    return old


def run_import(db: Session, rows: list, file_name: Optional[str], who: Optional[str],
               now: Optional[dt.datetime] = None) -> dict:
    now = now or dt.datetime.now()
    idx = build_index(rows)
    owners = []
    seen = set()
    for o in query.owners(db):
        k = owner_key(o)
        if k and k not in seen:
            seen.add(k)
            owners.append(k)
    rep: dict = {"at": now.isoformat(timespec="seconds"), "file": (file_name or "")[:200], "by": who or "",
                 "rows": idx["rows"], "valid": idx["valid"], "skipped": idx["skipped"], "owners": len(owners),
                 "matched": [], "ambiguous": [], "notfound": [], "departed": [], "refreshed": [],
                 "managers": [], "warnings": []}
    handled: set[int] = set()
    for name in owners:
        cands = idx["by_name"].get(name, [])
        existing = _users_by_name(db, name)
        if len(cands) == 1:
            cv = _cand_view(idx, cands[0])
            u, action = _apply(db, name, cv, now)
            db.flush()
            handled.add(u.id)
            rep["matched"].append(_matched_row(name, cv, action, "唯一"))
        elif len(cands) > 1:
            # 上次人工指定過（帳號上的員編仍在候選人裡）→ 沿用
            pinned = next((c for c in cands for u in existing if u.employee_id and u.employee_id == c["employee_id"]), None)
            if pinned:
                cv = _cand_view(idx, pinned)
                u, action = _apply(db, name, cv, now)
                db.flush()
                handled.add(u.id)
                rep["matched"].append(_matched_row(name, cv, action, "沿用上次指定"))
            else:
                rep["ambiguous"].append({"name": name, "candidates": [_cand_view(idx, c) for c in cands]})
        else:
            rep["notfound"].append({"name": name})
    # 其他已知員編／AD 登入帳號：更新信箱、或停用／查無 → 清掉
    to_clear_missing = []
    for u in db.execute(select(User)).scalars().all():
        if u.id in handled:
            continue
        emp = (u.employee_id or "").strip()
        p = idx["by_emp"].get(emp) if emp else None
        dis = idx["disabled_emp"].get(emp) if emp else None
        if not emp:
            uname = (u.username or "").strip().lower()
            p = idx["login_map"].get(uname)
            dis = idx["disabled_login"].get(uname) if p is None else None
            if p is None and dis is None:
                continue
        if p is not None:
            cv = _cand_view(idx, p)
            before = u.email
            _, action = _apply(db, u.display_name or "", cv, now, user=u)
            if action != "不變" or before != u.email:
                rep["refreshed"].append({"username": u.username, "name": u.display_name or "",
                                         "employee_id": p["employee_id"], "mail": p["mail"], "action": action})
        elif dis is not None:
            if u.email_source == SRC_IMPORT or ((u.email or "").strip().lower() == dis["mail"].lower() and dis["mail"]):
                old = _clear(u, "AD 已停用（%s 匯入）" % now.date().isoformat(), now)
                rep["departed"].append({"username": u.username, "name": u.display_name or "", "employee_id": dis["employee_id"],
                                        "old_email": old, "reason": "AD 已停用", "cleared": bool(old)})
            else:
                rep["departed"].append({"username": u.username, "name": u.display_name or "", "employee_id": dis["employee_id"],
                                        "old_email": u.email or "", "reason": "AD 已停用（信箱非 AD 帶入，未清，請人工確認）",
                                        "cleared": False})
        elif u.email_source == SRC_IMPORT and (u.email or "").strip():
            to_clear_missing.append(u)
    known = sum(1 for u in db.execute(select(User).where(User.employee_id.isnot(None))).scalars().all())
    limit = max(MISSING_CLEAR_MIN, int(known * MISSING_CLEAR_MAX_RATIO))
    if len(to_clear_missing) > limit:
        rep["warnings"].append("名單裡查無員編的帳號有 %d 個（超過 %d），可能上傳的是部分名單：這次不清信箱，請確認是完整 AD 匯出檔"
                               % (len(to_clear_missing), limit))
        for u in to_clear_missing:
            rep["departed"].append({"username": u.username, "name": u.display_name or "", "employee_id": u.employee_id or "",
                                    "old_email": u.email or "", "reason": "名單裡查無此員編（未清：數量異常）", "cleared": False})
    else:
        for u in to_clear_missing:
            emp = u.employee_id or ""
            old = _clear(u, "AD 名單查無此員編（%s 匯入）" % now.date().isoformat(), now)
            rep["departed"].append({"username": u.username, "name": u.display_name or "", "employee_id": emp,
                                    "old_email": old, "reason": "AD 名單查無此員編", "cleared": True})
    db.flush()
    # 查無／同名待確認：帳號現在還有沒有信箱（上面可能剛因停用被清掉）→ 催辦信寄誰
    for ent in rep["notfound"] + rep["ambiguous"]:
        has = next((u for u in _users_by_name(db, ent["name"]) if u.is_active and (u.email or "").strip()), None)
        ent["current_email"] = (has.email if has else "") or ""
        ent["note"] = "沿用帳號現有信箱" if has else "催辦信轉部門窗口"
    rep["managers"] = [{"name": m["name"], "employee_id": m["employee_id"], "manager_name": m["manager_name"],
                        "manager_email": m["manager_email"], "status": m["manager_status"]} for m in rep["matched"]]
    db.commit()
    appsettings.set_json(db, REPORT_KEY, rep)
    return dict(rep, skipped_rows=idx["skipped_rows"])   # 略過明細只回這次畫面，不存


def last_report(db: Session) -> Optional[dict]:
    return appsettings.get_json(db, REPORT_KEY, None)


def confirm_pick(db: Session, name: str, employee_id: str, who: Optional[str],
                 now: Optional[dt.datetime] = None) -> dict:
    """同名待確認：管理者從上次報告的候選人挑一位 → 寫入帳號，報告裡移到「已對上」。"""
    now = now or dt.datetime.now()
    rep = last_report(db)
    if not rep:
        raise ValueError("尚未匯入 AD 名單")
    key = owner_key(name)
    ent = next((a for a in rep.get("ambiguous") or [] if a.get("name") == key), None)
    if ent is None:
        raise ValueError("「%s」不在同名待確認清單" % name)
    cand = next((c for c in ent.get("candidates") or [] if c.get("employee_id") == (employee_id or "").strip()), None)
    if cand is None:
        raise ValueError("員編 %s 不是「%s」的候選人" % (employee_id, name))
    u, action = _apply(db, key, cand, now)
    db.commit()
    rep["ambiguous"] = [a for a in rep["ambiguous"] if a is not ent]
    row = _matched_row(key, cand, action, "人工指定（%s）" % (who or ""))
    rep["matched"].append(row)
    rep.setdefault("managers", []).append({"name": key, "employee_id": cand["employee_id"],
                                           "manager_name": row["manager_name"], "manager_email": row["manager_email"],
                                           "status": row["manager_status"]})
    appsettings.set_json(db, REPORT_KEY, rep)
    return {"report": rep, "user": u.username, "action": action}


def summary_text(rep: dict) -> str:
    sk = rep.get("skipped") or {}
    return ("file=%s rows=%d valid=%d owners=%d matched=%d ambiguous=%d notfound=%d departed=%d refreshed=%d "
            "skip(disabled=%d no_emp=%d no_mail=%d)" % (
                rep.get("file") or "", rep.get("rows", 0), rep.get("valid", 0), rep.get("owners", 0),
                len(rep.get("matched") or []), len(rep.get("ambiguous") or []), len(rep.get("notfound") or []),
                len(rep.get("departed") or []), len(rep.get("refreshed") or []),
                sk.get("disabled", 0), sk.get("no_employee_id", 0), sk.get("no_mail", 0)))
