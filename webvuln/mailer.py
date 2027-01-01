"""伺服器端寄信（一鍵發送催辦）。直連公司免認證 SMTP relay（smtplib，stdlib 零相依）。

一鍵發送＝把「逾期（可含近期到期）未結」弱點依負責人分組，每位負責人一封催辦信：
  寄件者＝操作者本人 email（登入時由 AD mail 屬性存入 User；無則用系統預設寄件人）
  收件者＝該負責人 email（同樣來自其 AD mail）
  查無該負責人 email → 轉寄給其部門窗口(dept_admin)；窗口也無 → 系統預設轉寄；再無 → 跳過
  副本＝操作者本人（cc_self）

dept_admin 操作時只處理自己部門的負責人（範圍由端點限定，見 main）。對 Excel 全程唯讀。
設定來自 appsettings.get_email_config()（DB，Super Admin 於畫面編輯、免重部署）。
"""
from __future__ import annotations

import datetime as dt
import functools
import logging
import smtplib
import uuid
from email.header import Header
from email.mime.text import MIMEText
from email.utils import formataddr, formatdate
from typing import Optional

from sqlalchemy import or_, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from . import access, config, names, query, roles
from .db import is_busy, safe_error
from .logic import CLOSE_OPEN, SUBMIT_STALE, overdue_days
from .query import display_host
from .models import Finding, MailLog, MailRun, User


# ── 收件人解析 ──
def resolve_owner(db: Session, owner: Optional[str], emp: Optional[str] = None) -> dict:
    """負責人 → 唯一的收件身分（V2.111；To 和主管 CC 都從這一筆來，不各查各的）。

    以 names.owner_key 比對啟用帳號的顯示名（「陳小美 AMY」＝「陳小美」）。
    回 {status: ok/none/conflict, user, email, manager_name, manager_email, reason}：
      · 有人工指定（ad_bound_by）的帳號 → 只用它
      · 有身分衝突標記 → conflict（不直寄，轉窗口）
      · 同名多個帳號、信箱不同 → conflict（不猜）
    """
    out = {"status": "none", "user": None, "email": None, "manager_name": None, "manager_email": None, "reason": ""}
    key = names.owner_key(owner)
    if not key:
        return out
    from . import directory
    person = directory.person_by_emp(db, emp) if emp else None
    if person is not None and not person.enabled:
        # 這列認定的那一位已停用：不往下用姓名找，免得改寄同名的另一人（W32-B）
        out.update(status="excluded", reason="%s 名錄顯示已停用，轉部門窗口" % person.chinese_name)
        return out
    if person is not None and person.chinese_name == key:   # 知道是哪一位（W18）：同名也直寄本人
        return _resolve_emp(db, out, person)
    # 名錄裡同名在職的人超過一位 → 不知道是哪一位，不直寄（裁判 R1；就算只有一位有帳號也一樣）
    # 停用的也算：同名其中一位停用，認不出的列不能就當成是剩下那位的（W32-B，同 identity）
    n_dir = sum(1 for p in directory.persons_by_name(db, key, enabled_only=False)
                if p.enabled or p.employee_id) if directory.active(db) else 0
    if n_dir > 1:
        out.update(status="conflict", reason="名錄同名 %d 人，轉部門窗口" % n_dir)
        return out
    us = [u for u in db.execute(select(User).where(User.is_active.is_(True))).scalars().all()
          if names.owner_key(u.display_name) == key]
    # 帳號有綁員編、名錄顯示已停用 → 排除（所有 To／CC 一致）
    gone = [directory.disabled_reason(db, u) for u in us]
    excluded = [w for w in gone if w]
    us = [u for u, w in zip(us, gone) if not w]
    if not us and excluded:
        out.update(status="excluded", reason="%s，轉部門窗口" % excluded[0])
        return out
    bound = [u for u in us if u.ad_bound_by and not u.ad_conflict]
    if bound:
        us = bound
    elif any(u.ad_conflict for u in us):
        c = next(u for u in us if u.ad_conflict)
        out.update(status="conflict", reason="AD 身分衝突待確認（%s），轉部門窗口" % c.ad_conflict)
        return out
    withmail = [u for u in us if (u.email or "").strip()]
    if not withmail:
        return out
    mails = {u.email.strip().lower() for u in withmail}
    if len(mails) > 1:
        out.update(status="conflict", reason="同名帳號 %d 個、信箱不同（待確認），轉部門窗口" % len(withmail))
        return out
    u = next((x for x in withmail if (x.manager_email or "").strip()), withmail[0])
    mgr = (u.manager_email or "").strip() or None
    if mgr and directory.email_disabled(db, mgr):   # AD 主管在名錄已停用 → 不副本
        mgr = None
        out["manager_note"] = "AD 主管名錄顯示已停用，不副本"
    out.update(status="ok", user=u, email=u.email.strip(),
               manager_name=((u.manager_name or "").strip() or None) if mgr else None,
               manager_email=mgr)
    return out


def _resolve_emp(db: Session, out: dict, person) -> dict:
    """以員編認定收件人：他綁定的帳號信箱優先，沒有就用名錄信箱。"""
    from . import directory
    us = [u for u in db.execute(select(User).where(User.is_active.is_(True),
                                                   User.employee_id == person.employee_id)).scalars().all()
          if (u.email or "").strip() and not u.ad_conflict]
    u = us[0] if us else None
    mail = (u.email if u is not None else person.email or "").strip()
    if not mail or directory.email_disabled(db, mail):
        return out
    mgr = ((u.manager_email if u is not None else person.manager_email) or "").strip() or None
    if mgr and directory.email_disabled(db, mgr):
        mgr = None
        out["manager_note"] = "AD 主管名錄顯示已停用，不副本"
    who = u if u is not None else person
    out.update(status="ok", user=u, email=mail, manager_email=mgr,
               manager_name=((who.manager_name or "").strip() or None) if mgr else None)
    return out


def _user_email(db: Session, display_name: Optional[str]) -> Optional[str]:
    """以負責人顯示名找收件信箱（見 resolve_owner）。"""
    return resolve_owner(db, display_name)["email"]


def _dept_admin_email(db: Session, department: Optional[str]) -> Optional[str]:
    """該部門窗口(dept_admin)的信箱；多位取第一個有信箱者。"""
    dept = (department or "").strip()
    if not dept:
        return None
    rows = db.execute(
        select(User).where(User.department == dept, User.is_active.is_(True))
    ).scalars().all()
    for u in rows:
        if (config.canon_role(u.role) == config.ROLE_DEPT_ADMIN and (u.email or "").strip()
                and not roles.directory_blocked(db, u)):
            return u.email.strip()
    return None


def resolve_recipients(db: Session, owner: str, dept: Optional[str], cfg: dict, windows: Optional[list] = None,
                       emp: Optional[str] = None) -> dict:
    """負責人 → 收件人（V2.113）。回 {to:[...], mode, reason, rule, ident, notes}。
    順序：①負責人名＝群組名 → 群組信箱 ②負責人本人（名錄／帳號）③設定窗口（名錄的人）
          ④角色窗口（部門窗口角色帳號，舊）⑤系統預設 ⑥寄不出。rule＝哪一條給的收件人（預覽顯示用）。
    windows＝呼叫端的部門窗口設定快照（一輪寄送用同一份）；None＝自己讀設定。"""
    from . import directory
    g = directory.group_by_name(db, owner)
    if g is not None and (g.email or "").strip():
        return {"to": [g.email.strip()], "mode": "send", "reason": "", "rule": "群組",
                "ident": {"status": "group", "user": None, "email": g.email.strip(), "manager_name": None,
                          "manager_email": None, "reason": ""}, "notes": []}
    ident = resolve_owner(db, owner, emp)
    if ident["status"] == "ok":
        return {"to": [ident["email"]], "mode": "send", "reason": "", "rule": "本人", "ident": ident,
                "notes": [ident["manager_note"]] if ident.get("manager_note") else []}
    special = ident["status"] in ("conflict", "excluded")
    why = (ident["reason"] or "").replace("，轉部門窗口", "") if special else "查無負責人信箱"
    wins, rule, notes = directory.dept_windows(db, dept, windows)
    if wins:
        return {"to": wins, "mode": "fallback", "reason": "%s，轉部門窗口" % why, "rule": rule, "ident": ident, "notes": notes}
    gf = (cfg.get("global_fallback") or "").strip()
    if gf:
        return {"to": [gf], "mode": "fallback", "reason": ("%s；部門無窗口信箱，轉系統預設" % why) if special
                else "查無負責人與窗口信箱，轉系統預設", "rule": "系統預設", "ident": ident, "notes": notes}
    return {"to": [], "mode": "skip", "reason": why if special else "查無信箱", "rule": "寄不出",
            "ident": ident, "notes": notes}


def resolve_recipient_ex(db: Session, owner: str, dept: Optional[str], cfg: dict) -> tuple:
    """回 (to, mode, reason, ident)。to＝第一個收件人（相容舊呼叫）；多位窗口請用 resolve_recipients。"""
    r = resolve_recipients(db, owner, dept, cfg)
    return (r["to"][0] if r["to"] else None), r["mode"], r["reason"], r["ident"]


def _resolve_recipient(db: Session, owner: str, dept: Optional[str], cfg: dict) -> tuple:
    """回 (to, mode, reason)。mode: send（負責人本人）/ fallback（轉窗口或系統預設）/ skip。"""
    return resolve_recipient_ex(db, owner, dept, cfg)[:3]


# ── 清單 ──






def build_plan(db: Session, cfg: dict, department: Optional[str] = None,
               today: Optional[dt.date] = None) -> list[dict]:
    """依負責人分組的寄送計畫（不寄信）。department 給值＝只算該部門（dept_admin 範圍）。
    V3.001（U17）：跟自動催辦信同一套規則——「自動寄信排程 → 催辦天數」內到期（含已逾期）＋期限待確認；
    送審中（等資安處理）不催。信件內容也用同一個格式（dunning_body）。"""
    from . import automail
    today = today or dt.date.today()
    _am = automail.get_settings(db)
    days = int(_am.get("dunning_days") or 60)
    _wins = {d.get("department"): (d.get("windows") or []) for d in (_am.get("departments") or []) if isinstance(d, dict)}
    by_owner: dict[str, list] = {}
    for r in query.find(db, department=department, today=today):
        sec = automail.dunning_section(r, days)
        if sec not in (automail.SEC_DUE, automail.SEC_NODUE):
            continue
        it = {"host": r.get("host"), "name": r.get("name"), "severity": r.get("severity"),
              "sheet_key": r.get("sheet_key"), "department": r.get("department"),
              "effective_due": r.get("effective_due"), "overdue_days": r.get("overdue_days"),
              "target_date": r.get("target_date"), "section": sec,
              "due_text": automail._due_text(r, today) if sec == automail.SEC_DUE else automail.NODUE_TEXT,
              "progress_text": automail._progress_text(r)}
        f = db.get(Finding, r["id"]) if r.get("id") else None
        emp = (f.owner_emp if f is not None else None) or ""
        by_owner.setdefault(((r.get("owner") or "").strip() or "（未指定）", emp), []).append(it)
    plan = []
    for (owner, emp), items in by_owner.items():
        items.sort(key=lambda it: (it["section"] != automail.SEC_DUE, it.get("effective_due") or "9999-12-31"))
        tally: dict[str, int] = {}
        for it in items:
            d = (it.get("department") or "").strip()
            if d:
                tally[d] = tally.get(d, 0) + 1
        dept = max(sorted(tally.items()), key=lambda kv: kv[1])[0] if tally else None   # 同票取字典序，結果穩定
        rr = resolve_recipients(db, owner, dept, cfg, _wins.get(dept) or [], emp or None)   # 部門有多位窗口時都收到（同自動催辦）
        plan.append({
            "owner": owner, "department": dept, "count": len(items),
            "to": (", ".join(rr["to"]) or None), "to_list": list(rr["to"]), "mode": rr["mode"], "reason": rr["reason"], "days": days,
            "items": items,
        })
    plan.sort(key=lambda p: -p["count"])
    return plan


# ── 信件內容 ──
def _subject(cfg: dict, owner: str, count: int, today: dt.date) -> str:
    return "%s%s 弱點待處理 %d 筆（%s）" % (
        cfg.get("subject_prefix") or "", owner, count, today.isoformat())




def sender_from(cfg: dict, sender) -> Optional[str]:
    """操作者本人信箱；無則用系統預設寄件人。兩者皆無回 None（無法寄）。"""
    em = (getattr(sender, "email", None) or "").strip()
    if em:
        return em
    return (cfg.get("from_default") or "").strip() or None


# ── 手動寄送（催辦、週報）：寄送輪（P18 設計 2.2、2.6、2.11）──
# automail／mailrun 都 import 本模組，所以在函式內才 import。
MAIL_BUSY_SENT = "系統忙碌：信件可能已經寄出，請先到寄送紀錄確認，不要直接重寄"
MAIL_BUSY_LOCKED = "尚未寄出，但系統忙碌、這一輪仍佔著，請先看寄送紀錄"
MAIL_BUSY_BEFORE = "系統忙碌，沒有寄出任何信件，請再試"
CLI_USER = "(每週排程)"
RUN_LIST_LIMIT = 300                      # 輪次清單上限（沿用發信紀錄畫面的 300）
_ANY = object()                           # 沒給 expected_last_run_id（命令列、程式內部呼叫）
_BUSY_TITLE = {"reminders": "有另一批催辦正在寄送", "weekly": "另一批週報寄送中"}
_OWN_TITLE = {"reminders": "這批催辦正在寄送", "weekly": "這批週報正在寄送"}   # 同一識別碼重送
# 部門窗口看「全部門」輪只回這些（編號、時間、筆數與狀態，不含寄送人、錯誤文字與收件人）
_PUBLIC_KEYS = ("run_id", "kind", "at", "run_status", "incomplete", "is_stale", "can_new_request",
                "sent", "fallback", "failed", "partial", "skipped", "pending", "uncertain",
                "in_flight")


def run_view(db: Session, run, now: dt.datetime, items: Optional[list] = None) -> dict:
    """任一類別的輪摘要。催辦與週報：改寄窗口的筆數另計 fallback（sent 不含它），沒有信種小計。"""
    from . import automail
    items = automail._run_items(db, run.id) if items is None else items
    out = automail.run_summary(db, run, now, items)
    if run.kind in ("reminders", "weekly"):
        out["fallback"] = sum(1 for r in items if r.mode == "fallback" and r.status in ("ok", "confirmed"))
        out["sent"] -= out["fallback"]
        out["summary"] = []
    return out


def _item_view(r) -> dict:
    return {"item_key": r.item_key, "owner": r.owner, "mode": r.mode, "to": r.to or "", "cc": r.cc or "",
            "status": r.status, "count": r.count, "error": r.error or ""}


def _runs_query(kind: Optional[str], scope_dept: Optional[str] = None):
    q = select(MailRun.__table__)
    if kind:
        q = q.where(MailRun.kind == kind)
    if scope_dept is not None:            # 部門範圍＝本部門＋全部門（NULL）的輪
        q = q.where(or_(MailRun.scope_dept == scope_dept, MailRun.scope_dept.is_(None)))
    return q.order_by(MailRun.id.desc())


def last_run_id(db: Session, kind: str, scope_dept: Optional[str] = None) -> Optional[int]:
    row = db.execute(_runs_query(kind, scope_dept).limit(1)).first()
    return row.id if row is not None else None


def visible_run(db: Session, run, now: dt.datetime, viewer_dept: Optional[str], detail: bool = False) -> Optional[dict]:
    """依身分過濾的輪摘要。viewer_dept None＝最高管理員；否則是部門窗口（空字串＝窗口沒設部門）。
    看不到回 None。"""
    from . import automail
    if viewer_dept is not None:
        if run.kind != "reminders" or run.scope_dept not in (None, viewer_dept):
            return None
    items = automail._run_items(db, run.id)
    out = run_view(db, run, now, items)
    if viewer_dept is not None and run.scope_dept is None:
        return {k: out[k] for k in _PUBLIC_KEYS}
    if detail:
        out["details"] = [_item_view(r) for r in items]
    return out


def recent_runs(db: Session, now: dt.datetime, viewer_dept: Optional[str], kind: Optional[str] = None,
                scope_dept: Optional[str] = None) -> list:
    """輪次清單（新到舊，最多 RUN_LIST_LIMIT 筆）。"""
    if viewer_dept is not None:
        kind, scope_dept = "reminders", viewer_dept
    rows = db.execute(_runs_query(kind, scope_dept).limit(RUN_LIST_LIMIT)).all()
    return [v for v in (visible_run(db, r, now, viewer_dept) for r in rows) if v is not None]


def _refused(db: Session, kind: str, scope_dept: Optional[str], code: str, detail: str, run_id: Optional[int] = None,
             counts: Optional[dict] = None):
    from . import automail
    return automail.RunRefused(code, detail, run_id=run_id, last_run_id=last_run_id(db, kind, scope_dept),
                               counts=counts)


def _in_progress(db: Session, kind: str, run_id: int, scope_dept: Optional[str], viewer_dept: Optional[str],
                 now: dt.datetime, own: bool = False):
    """被擋住。部門窗口撞到別的範圍的那一批：只說有人在寄，不回明細。"""
    from . import automail
    run = automail._run_row(db, run_id)
    if run is None or (viewer_dept is not None and run.scope_dept != viewer_dept):
        return _refused(db, kind, scope_dept, "in_progress", _BUSY_TITLE[kind])
    c = automail._counts(db, run, now)
    title = (_OWN_TITLE if own else _BUSY_TITLE)[kind]
    return _refused(db, kind, scope_dept, "in_progress",
                    "%s，請稍後再看寄送紀錄（%s）" % (title, automail._counts_text(c)), run.id, c)


def _result(db: Session, run_id: int, now: dt.datetime, meta: Optional[dict] = None,
            replayed: bool = False) -> dict:
    """寄送端點的回應（設計 2.11「摘」）。meta＝本次組信的 {item_key: 畫面欄位}；回放時沒有，由資料列推。"""
    from . import automail
    run, items = automail._run_row(db, run_id), automail._run_items(db, run_id)
    rec = run_view(db, run, now, items)
    details = []
    for r in items:
        d = _item_view(r)
        d.update((meta or {}).get(r.item_key) or {})     # 資料列有長度上限，畫面給完整值
        details.append(d)
    out = {k: rec[k] for k in ("run_id", "run_status", "incomplete", "is_stale", "can_new_request", "sent",
                               "fallback", "failed", "partial", "skipped", "pending", "uncertain", "in_flight",
                               "error")}
    out.update(details=details, replayed=replayed, record_pending=False,
               last_run_id=last_run_id(db, run.kind, run.scope_dept))
    return out


def _replay(db: Session, kind: str, request_id: str, by_user: str, scope_dept: Optional[str], params: dict,
            now: dt.datetime) -> Optional[dict]:
    """同一個 request_id 再送：類別、人、範圍、參數全符合才回那一輪的現況，一律不寄。沒送過回 None。"""
    from . import automail

    def _find():
        return db.execute(select(MailRun.__table__).where(MailRun.request_id == request_id)).one_or_none()

    run = _find()
    if run is None:
        return None
    if run.status == "sending" and automail._is_stale(run.heartbeat_at, now):
        try:
            automail._reconcile(db, automail.get_settings(db), now)
        except OperationalError as e:   # 往外丟會變成「沒有寄出任何信件」，但那一輪可能已寄出一部分
            if not is_busy(e):
                raise
            db.rollback()               # 對帳寫不進去：下面只讀那一輪的現況回應
        run = _find()
    if (run.kind, run.by_user, run.scope_dept, run.scope_params) != (kind, by_user[:100], scope_dept, params):
        raise _refused(db, kind, scope_dept, "request_conflict", "這個請求識別碼已經用在另一次寄送，請重新整理網頁")
    if run.status == "sending":
        refused = _in_progress(db, kind, run.id, scope_dept, None, now, own=True)
        refused.body["is_stale"] = automail._is_stale(run.heartbeat_at, now)
        raise refused
    return _result(db, run.id, now, replayed=True)


def _open_and_send(db: Session, *, kind: str, items: list, mails: dict, meta: dict, email_cfg: dict,
                   request_id: str, expected_last_run_id, trigger: str, by_user: str, sender_name: str,
                   scope_dept: Optional[str], params: dict, hooks, now: dt.datetime,
                   viewer_dept: Optional[str] = None) -> dict:
    """開輪（鎖、最近一輪比對在寫鎖內）→ 逐封 → 收尾。組信要在呼叫本函式前做完。"""
    from . import automail, mailrun
    db.rollback()                         # 組信只讀：結束讀取交易再取寫鎖

    def _check(s: Session) -> None:
        if expected_last_run_id is not _ANY and expected_last_run_id != last_run_id(s, kind, scope_dept):
            raise _refused(s, kind, scope_dept, "stale_view", "畫面資料已過期（剛剛有另一次寄送），請重新整理後再試")

    for attempt in (1, 2):
        try:
            opened = mailrun.open_run(
                db, kind=kind, items=items, request_id=request_id, trigger=trigger, by_user=by_user,
                sender=sender_name, now=now, scope_dept=scope_dept, scope_params=params, check=_check)
            break
        except mailrun.DuplicateRequest:
            return _replay(db, kind, request_id, by_user, scope_dept, params, now)
        except mailrun.LockHeld as e:
            if attempt == 1:              # 停滯的輪（程序中途停掉）先解開再試一次
                automail._reconcile(db, automail.get_settings(db), now)
                continue
            raise _in_progress(db, kind, e.run_id, scope_dept, viewer_dept, now)
    hooks.opened(opened.run_id)
    automail._send(db, opened, mails, email_cfg, None, now, hooks)
    return _result(db, opened.run_id, now, meta)


def _compose_mail(from_addr: str, to: str, cc: list, subject: str, body: str) -> str:
    return _build_message(from_addr, to, cc, subject, body).as_string()


# ── 寄送 ──
def _build_message(from_addr: str, to: str, cc: list, subject: str, body: str):
    msg = MIMEText(body, "plain", "utf-8")
    msg["Subject"] = Header(subject, "utf-8")
    msg["From"] = formataddr((str(Header("弱點彙總系統", "utf-8")), from_addr))
    msg["To"] = to
    if cc:
        msg["Cc"] = ", ".join(cc)
    msg["Date"] = formatdate(localtime=True)
    return msg


def send_plan(db: Session, cfg: dict, sender, selected_owners: Optional[list] = None,
              department: Optional[str] = None, today: Optional[dt.date] = None, *,
              request_id: Optional[str] = None, expected_last_run_id=_ANY, hooks=None,
              viewer_dept: Optional[str] = None) -> dict:
    """實際寄送（一輪）。回設計 2.11 的「摘」（含 sent／fallback／skipped／failed／details）。

    丟 ValueError 給呼叫端轉 400：未啟用／未設 SMTP／寄件者無信箱。
    丟 automail.RunRefused（ValueError 子類）轉 409。viewer_dept＝部門窗口的部門（最高管理員給 None）。
    """
    from . import automail, mailrun
    hooks = hooks or automail.SendHooks()
    request_id = request_id or uuid.uuid4().hex
    now = dt.datetime.now()
    by_user = getattr(sender, "username", None) or ""
    sender_name = by_user or "(未登入)"
    from_addr = sender_from(cfg, sender)           # 要在任何 rollback 之前讀完寄件人
    scope_dept = department or None
    params = {"department": scope_dept, "sheet": query.SHEET_SCOPE.get(),
              "owners": None if selected_owners is None else sorted(set(selected_owners))}
    done = _replay(db, "reminders", request_id, by_user, scope_dept, params, now)
    if done is not None:
        return done

    if not cfg.get("enabled"):
        raise ValueError("尚未啟用一鍵發送（請最高管理員於 Email／SMTP 設定開啟）")
    if not (cfg.get("smtp_host") or "").strip():
        raise ValueError("尚未設定 SMTP 主機（請最高管理員於 Email／SMTP 設定填寫）")
    if not from_addr:
        raise ValueError("寄件者無信箱，且未設定系統預設寄件人（from_default）")

    today = today or dt.date.today()
    plan = build_plan(db, cfg, department=department, today=today)
    if selected_owners is not None:
        want = set(selected_owners)
        plan = [p for p in plan if p["owner"] in want]

    cc_base = [from_addr] if cfg.get("cc_self") else []
    bcc = (cfg.get("copy_to") or "").strip()   # 系統總備份信箱：每封密件備份一份

    items, mails, meta = [], {}, {}
    used: dict = {}
    for p in plan:
        owner, mode, to = p["owner"], p["mode"], p["to"]
        used[owner] = used.get(owner, 0) + 1
        # 同名兩位會各有一封：逐封鍵要分開，否則整批寫不進去（W32-B）
        ikey = owner if used[owner] == 1 else "%s｜%d" % (owner, used[owner])
        to_list = p.get("to_list") or ([to] if to else [])
        if mode == "skip" or not to_list:
            items.append(mailrun.Item(item_key=ikey, status="skip", owner=owner, mode="skip", count=p["count"],
                                      error=p.get("reason") or "查無信箱"))
            meta[ikey] = {"owner": owner}
            continue
        cc = [c for c in cc_base if c and c.lower() not in {x.lower() for x in to_list}]
        note = p.get("reason") if mode == "fallback" else ""
        subject = _subject(cfg, owner, p["count"], today)
        body = dunning_body(owner, p["items"], today, p.get("days") or 60, (cfg.get("site_url") or ""), note, manual=True)
        envelope = to_list + cc + ([bcc] if bcc and bcc not in (to_list + cc) else [])
        items.append(mailrun.Item(item_key=ikey, owner=owner, to=to, cc=", ".join(cc), mode=mode, count=p["count"]))
        mails[ikey] = mailrun.Mail(from_addr, envelope,
                                    functools.partial(_compose_mail, from_addr, to, cc, subject, body))
        meta[ikey] = {"owner": owner, "to": to, "cc": ", ".join(cc)}

    return _open_and_send(db, kind="reminders", items=items, mails=mails, meta=meta, email_cfg=cfg,
                          request_id=request_id, expected_last_run_id=expected_last_run_id, trigger="manual",
                          by_user=by_user, sender_name=sender_name, scope_dept=scope_dept, params=params,
                          hooks=hooks, now=now, viewer_dept=viewer_dept)


def build_sample(db: Session, cfg: dict, owner: Optional[str] = None,
                 department: Optional[str] = None, today: Optional[dt.date] = None) -> dict:
    """產一封範例信（寄前預覽內容用）。owner 給值取該人；否則取計畫中第一位。"""
    today = today or dt.date.today()
    plan = build_plan(db, cfg, department=department, today=today)
    if not plan:
        return {"ok": False, "message": "目前無待催辦項目"}
    p = next((x for x in plan if x["owner"] == owner), None) if owner else plan[0]
    if p is None:
        p = plan[0]
    note = p.get("reason") if p["mode"] == "fallback" else ""
    return {
        "ok": True, "owner": p["owner"], "to": p["to"], "mode": p["mode"],
        "subject": _subject(cfg, p["owner"], p["count"], today),
        "body": dunning_body(p["owner"], p["items"], today, p.get("days") or 60, (cfg.get("site_url") or ""), note, manual=True),
    }


# ── #8 每週部門週報（排程寄給有開啟的部門窗口 dept_admin）──
def _compare_lines(cp: dict) -> list[str]:
    """「與上次匯入比較」一句話＋重點變化（週報與自動盤點週報共用；2026-10-27 抽出）。"""
    lines = ["與上次匯入比較（%s → 本次）：%s" % ((cp.get("prev") or {}).get("asof", "")[:16].replace("T", " "),
                                            cp.get("summary", ""))]
    for m in cp.get("metrics") or []:
        if m["key"] in ("unresolved", "overdue", "need_apply", "submitted", "applied", "todo", "subext"):
            lines.append("· %s：%s → %d（%s）" % (m["label"].strip(), "—" if m["prev"] is None else m["prev"], m["cur"],
                                               "—" if m["delta"] is None else "%+d" % m["delta"]))
    return lines


STALE_DATA_DAYS = 14   # 資料超過幾天沒更新，盤點週報加一行警告（2026-10-27）


def _att_row(i: int, d: dict, extra: str = "") -> str:
    return "  %d. %s｜%s｜%s｜%s%s" % (i, d.get("owner") or "（未指定）", d.get("host") or "", d.get("name") or "",
                                    d.get("severity") or "", extra)


def _cap_lines(rows: list, cap: int, fmt) -> list[str]:
    out = [fmt(i, d) for i, d in enumerate(rows[:cap], 1)]
    if len(rows) > cap:
        out.append("  …另 %d 筆，請上系統查看完整清單" % (len(rows) - cap))
    return out


def _attention_lines(att: dict) -> list[str]:
    """盤點週報「要窗口追的」（V2.109）：我方待辦（已逾期、缺期限）與等資安處理（我方已送件）分開算。"""
    cap = int(att.get("cap") or 30)
    own, nodue, wait = att.get("own_overdue") or [], att.get("nodue") or [], att.get("waiting") or []
    lines = ["一、本週要追的（請窗口處理）",
             "【我方待辦】",
             "· 已逾期（不含送審中）：%d 筆" % len(own)]
    lines += _cap_lines(own, cap, lambda i, d: _att_row(i, d, "｜到期 %s（逾期 %s 天）｜進度：%s" % (
        d.get("effective_due") or "—", d.get("overdue_days"), d.get("progress") or "未回報")))
    lines.append("· 缺期限・待確認：%d 筆（目前無法計算剩餘天數，請負責人向資安確認到期日）" % len(nodue))
    lines += _cap_lines(nodue, cap, lambda i, d: _att_row(i, d, "｜進度：%s" % (d.get("progress") or "未回報")))
    lines += ["【等資安處理（我方已送件）】（僅供參考）",
              "· 送審中：%d 筆（其中已逾期 %d 筆、送審逾時 %d 筆）：我方已送件，等資安更新 Excel；不需處理。" % (
                  len(wait), att.get("waiting_overdue", 0), att.get("waiting_stale", 0))]

    def _w(i, d):
        flags = []
        if (d.get("overdue_days") or 0) > 0:
            flags.append("已逾期 %d 天" % d["overdue_days"])
        if d.get("progress_state") == SUBMIT_STALE:
            flags.append("送審逾時")
        return _att_row(i, d, "｜%s｜已送審 %s 天｜到期 %s%s" % (
            d.get("progress") or "送審中", d.get("submit_days") if d.get("submit_days") is not None else "?",
            d.get("effective_due") or "—", ("｜⚠ " + "、".join(flags)) if flags else ""))
    lines += _cap_lines(wait, cap, _w)
    return lines


def inventory_body(rep: dict, dept: str, site_url: str, today: dt.date) -> str:
    """自動排程「盤點狀態」週報內文（寄部門窗口；2026-10-27）。數字全部取 query.weekly_report 同一套口徑。"""
    fr = rep.get("freshness") or {}
    imp = (fr.get("imported_at") or "")[:10]
    ago = fr.get("days_ago")
    pg = rep.get("progress") or {}
    need, sub, app_ = rep.get("need_apply_count", 0), rep.get("submitted_count", 0), rep.get("applied_count", 0)
    nodue = rep.get("no_due_count", 0)   # 缺期限・待確認（V2.108）
    universe = rep.get("apply_universe", need + sub + app_ + nodue)
    lines = ["%s 弱點盤點狀態週報（%s）" % (dept, today.isoformat()), ""]
    lines.append("資料日期：%s" % ("%s 匯入（%s 天前）" % (imp, ago) if imp else "尚無匯入資料"))
    if ago is not None and ago > STALE_DATA_DAYS:
        lines.append("⚠ 資料已超過 %d 天未更新，以下數字可能不是最新，請確認是否已匯入最新彙總表。" % STALE_DATA_DAYS)
    att = rep.get("attention")
    if att is not None:
        lines += [""] + _attention_lines(att)
    lines += [
        "",
        "%s、盤點數字（未結案，含送審中，與資安 Excel 同口徑）" % ("二" if att is not None else "一"),
        "· 未結：%d" % rep.get("unresolved", 0),
        "· 已逾期：%d（其中高風險 %d）" % (rep.get("overdue", 0), rep.get("high_risk_overdue", 0)),
        "· 近期到期（30 天內）：%d" % rep.get("soon", 0),
        "· 需申請：%d ＝ 應申請未申請 %d ＋ 送審中（等核准）%d ＋ 已核准 %d ＋ 缺期限・待確認 %d" % (
            universe, need, sub, app_, nodue),
        "· 暫無需申請：%d" % max(0, rep.get("unresolved", 0) - universe),
        "· 送審逾時（送審超過 %s 天仍未核准）：%d" % (rep.get("submit_stale_days", ""), rep.get("submitted_stale_count", 0)),
        "· 待追查：%d" % pg.get("flagged", 0),
        # 資安已確認結案（2026-10-28）：上面的數字都已扣掉；這行說明 Excel 跟系統差在哪
        "· 資安已確認待 Excel 更新 %d 筆（其中超過 %s 天 %d 筆）" % (
            rep.get("sec_confirmed_count", 0), rep.get("confirm_stale_days", 14), rep.get("sec_confirmed_stale_count", 0)),
        "",
        "%s、與上次匯入比較" % ("三" if att is not None else "二"),
    ]
    cp = rep.get("compare") or {}
    if cp.get("has_prev"):
        lines += _compare_lines(cp)
    else:
        lines.append("（%s）" % (cp.get("reason") or "無上一次匯入可比較"))
    if site_url:
        lines += ["", "系統網址（可看明細、列印週報）：%s" % site_url.rstrip("/")]
    lines += ["", "（本信由弱點彙總系統每週自動發送）"]
    return "\n".join(lines)


def _sheet_tag(it: dict) -> str:
    """催辦信每列標來源工作表（例：［4-滲透測試］），負責人才知道去 Excel 哪張表找（2026-11-26 使用者）。"""
    k = (it.get("sheet_key") or "").strip()
    return "［%s］" % k if k else ""


def dunning_body(owner: str, items: list[dict], today: dt.date, days: int,
                 site_url: str = "", note: str = "", escalate_cc: Optional[list] = None,
                 escalate_days: int = 14, manual: bool = False) -> str:
    """自動排程催辦信內文（寄負責人；2026-10-27，V2.109 分段）。
    items 已排序：section="due"（N 天內到期，含已逾期）在前、"nodue"（期限待確認）在後；
    escalate=True 的列標 ★（升級項目，副本主管）。送審中（等資安處理）的列不會在 items 裡。"""
    due = [it for it in items if it.get("section", "due") == "due"]
    nodue = [it for it in items if it.get("section") == "nodue"]
    n_esc = sum(1 for it in due if it.get("escalate"))
    lines = ["%s 您好：" % owner, "",
             "以下是您負責、尚未修補的弱點，共 %d 筆（%s）：" % (len(items), today.isoformat())]
    if n_esc:
        lines.append("※ 其中 %d 筆標 ★ 為升級項目（已逾期，或 %d 天內到期但未填預計完成日／預計完成日已過）%s。" % (
            n_esc, escalate_days, "，本信已副本主管：" + "、".join(escalate_cc) if escalate_cc else ""))
    lines.append("")
    sec = 0
    if due:
        sec += 1
        lines.append("%s、%d 天內到期（含已逾期），共 %d 筆（依到期日排序）：" % ("一二三"[sec - 1], days, len(due)))
        for i, it in enumerate(due, 1):
            lines.append("%d. %s%s%s｜%s｜%s｜到期 %s（%s）｜預計完成 %s｜處理進度：%s" % (
                i, _sheet_tag(it), "★ " if it.get("escalate") else "", it.get("host") or "", it.get("name") or "",
                it.get("severity") or "", it.get("effective_due") or "—", it.get("due_text") or "",
                it.get("target_date") or "未填", it.get("progress_text") or "未回報"))
        lines.append("")
    if nodue:
        sec += 1
        lines.append("%s、期限待確認（請向資安確認到期日），共 %d 筆：" % ("一二三"[sec - 1], len(nodue)))
        for i, it in enumerate(nodue, 1):
            lines.append("%d. %s%s｜%s｜%s｜%s｜處理進度：%s" % (
                i, _sheet_tag(it), it.get("host") or "", it.get("name") or "", it.get("severity") or "",
                it.get("due_text") or "目前無法計算剩餘天數，請向資安確認到期日", it.get("progress_text") or "未回報"))
        lines.append("（彙總表上沒有可用的到期日，目前無法計算剩餘天數；請向資安確認到期日，避免不知不覺逾期。）")
        lines.append("")
    lines += ["請儘速修補；無法如期完成請依程序申請展延／例外，並在系統填預計完成日。",
              "已送展延／例外審核（送審中）的項目我方已送件、等資安更新，不列在本信。",
              "",
              "【負責人怎麼來的】本信依資安《弱點彙總表》各工作表的「負責人」欄寄送（每列前面［］是工作表名稱）。",
              "若其中有不是您負責的資產，請依資安流程申請變更負責人；資安更新彙總表後，系統下次就會改寄新負責人。",
              "（部門窗口若已在系統內暫時改派，本信以系統的負責人為準；彙總表上的正式負責人仍須依資安流程變更。）"]
    if site_url:
        lines.append("系統網址：%s" % site_url.rstrip("/"))
    lines.append("（本信由弱點彙總系統%s，請勿直接回覆）" % ("發送" if manual else "每週自動發送"))
    if note:
        lines += ["", note]
    return "\n".join(lines)


def _weekly_body(rep: dict, dept: str, site_url: str) -> str:
    ch = rep.get("change") or {}
    tg = rep.get("target") or {}
    lines = [
        "%s 部門弱點週報（%s）" % (dept, rep.get("today", "")),
        "",
        "未結案：%d　逾期：%d　高風險且逾期：%d" % (
            rep.get("unresolved", 0), rep.get("overdue", 0), rep.get("high_risk_overdue", 0)),
        "應申請未申請：%d　送審中（等核准）：%d　已核准展延／例外：%d" % (
            rep.get("need_apply_count", 0), rep.get("submitted_count", 0), rep.get("applied_count", 0)),
        "預計完成未回報：%d　已逾自訂完成日：%d" % (
            tg.get("no_target", 0), tg.get("target_overdue", 0)),
    ]
    if ch.get("has_prev"):
        moved = (ch.get("moved_in", 0), ch.get("moved_out", 0))
        lines.append("本週變化：新增 %d、解決 %d%s（淨 %+d）" % (
            ch.get("new", 0), ch.get("resolved", 0),
            "、換人移入 %d、換人移出 %d" % moved if any(moved) else "", ch.get("delta", 0)))
    cp = rep.get("compare") or {}
    if cp.get("has_prev"):
        lines += [""] + _compare_lines(cp)
    lines += ["", "最需要處理（落後清單前幾筆）："]
    for d in (rep.get("overdue_list") or [])[:8]:
        lines.append("· %s｜%s｜%s｜逾期 %s 天" % (
            d.get("owner") or "", d.get("host") or "", d.get("severity") or "",
            d.get("overdue_days")))
    if not (rep.get("overdue_list")):
        lines.append("（目前無逾期項目）")
    if site_url:
        lines += ["", "完整週報（可列印／存 PDF）：%s" % site_url.rstrip("/")]
    lines += ["", "（本信由弱點彙總系統每週一自動發送；如不需要可於系統內關閉）"]
    return "\n".join(lines)


def _weekly_still_ok(db: Session, username: str, dept: str) -> Optional[str]:
    """週報這一封寄出前再看一次：停用、停權、角色收回、換部門、關掉週報都不寄（回原因）。"""
    u = db.execute(select(User).where(User.username == username)).scalars().first()
    if u is None or not u.is_active:
        return "寄出前帳號已停用"
    if roles.directory_blocked(db, u):
        return "名錄顯示已停用"
    if not access.perm_for(db, u).can_send:
        return "目前角色不能收部門週報"
    if not u.weekly_report:
        return "寄出前已關閉週報"
    if (u.department or "").strip() != dept:
        return "寄出前部門已變更"
    return None


def send_weekly(db: Session, cfg: dict, today: Optional[dt.date] = None,
                only_usernames: Optional[list] = None, *, request_id: Optional[str] = None,
                expected_last_run_id=_ANY, hooks=None, by_user: Optional[str] = None,
                trigger: str = "manual") -> dict:
    """寄部門週報給『有開啟 weekly_report 且有信箱』的部門窗口（一輪）。

    寄件人用 from_default。only_usernames 給值＝只寄這些人（測試用）。by_user 不給＝命令列排程。
    回設計 2.11 的「摘」。設定未啟用/未設 SMTP/無 from_default → ValueError。
    所有信在開輪前組好；單一收件人組信失敗只記那一封 failed。
    """
    from . import automail, mailrun
    hooks = hooks or automail.SendHooks()
    request_id = request_id or uuid.uuid4().hex
    now = dt.datetime.now()
    by_user = CLI_USER if by_user is None else by_user
    params = {"sheet": query.SHEET_SCOPE.get(),
              "usernames": None if only_usernames is None else sorted(set(only_usernames))}
    done = _replay(db, "weekly", request_id, by_user, None, params, now)
    if done is not None:
        return done

    if not cfg.get("enabled"):
        raise ValueError("尚未啟用寄信（Email／SMTP 設定）")
    if not (cfg.get("smtp_host") or "").strip():
        raise ValueError("尚未設定 SMTP 主機")
    from_addr = (cfg.get("from_default") or "").strip()
    if not from_addr:
        raise ValueError("每週排程為自動寄送，需先設定『系統預設寄件人 from_default』")

    today = today or dt.date.today()
    site_url = (cfg.get("site_url") or "").strip()
    bcc = (cfg.get("copy_to") or "").strip()
    prefix = cfg.get("subject_prefix") or ""

    admins = db.execute(
        select(User).where(User.weekly_report.is_(True), User.is_active.is_(True))
    ).scalars().all()
    if only_usernames is not None:
        want = set(only_usernames)
        admins = [u for u in admins if u.username in want]
    # 先取成一般值：組信中任何 rollback 都不必回頭重讀帳號
    people = [(u.username, u.display_name or u.username, (u.email or "").strip(), (u.department or "").strip(),
               access.perm_for(db, u).can_send,   # 寄送當下的角色為準
               roles.directory_blocked(db, u))
              for u in admins]

    items, mails, meta = [], {}, {}
    for key, label, email, dept, can_send, blocked in people:
        meta[key] = {"owner": label, "to": email, "dept": dept}
        row = {"item_key": key, "owner": label, "to": email, "mode": "weekly"}
        if blocked:
            items.append(mailrun.Item(status="skip", error="名錄顯示已停用", **row))
            continue
        if not can_send:
            items.append(mailrun.Item(status="skip", error="目前角色不能收部門週報", **row))
            continue
        if not email or not dept:
            items.append(mailrun.Item(status="skip", error="無信箱" if not email else "未設部門", **row))
            continue
        try:
            rep = query.weekly_report(db, department=dept, today=today, with_apply_stats=False)
            try:   # 與上次匯入比較：主管看數字（失敗就不放，不擋寄信）
                from . import changes
                rep["compare"] = changes.compare(db, department=dept, today=today)
            except Exception:  # noqa: BLE001
                rep["compare"] = None
            subject = "%s%s 部門週報（%s）" % (prefix, dept, today.isoformat())
            body = _weekly_body(rep, dept, site_url)
        except Exception as e:  # noqa: BLE001
            if isinstance(e, OperationalError) and is_busy(e):
                raise      # 資料庫忙碌：整批還沒寫任何東西，不可記成這個人的失敗
            items.append(mailrun.Item(status="failed", error=str(e)[:200], **row))
            continue
        envelope = [email] + ([bcc] if bcc and bcc != email else [])
        items.append(mailrun.Item(**row))
        mails[key] = mailrun.Mail(from_addr, envelope,
                                  functools.partial(_compose_mail, from_addr, email, [], subject, body),
                                  skip=functools.partial(_weekly_still_ok, username=key, dept=dept))

    return _open_and_send(db, kind="weekly", items=items, mails=mails, meta=meta, email_cfg=cfg,
                          request_id=request_id, expected_last_run_id=expected_last_run_id, trigger=trigger,
                          by_user=by_user, sender_name=CLI_USER, scope_dept=None, params=params,
                          hooks=hooks, now=now)


def send_test(cfg: dict, sender, to: Optional[str] = None, hooks=None) -> dict:
    """寄一封測試信給自己（或指定 to）。回 {ok, message}。不需 enabled，但需 SMTP 設定。
    hooks.on_send_start 在 sendmail 之前呼叫（遇忙時才知道信可能已寄出）。"""
    host = (cfg.get("smtp_host") or "").strip()
    if not host:
        return {"ok": False, "message": "尚未設定 SMTP 主機"}
    from_addr = sender_from(cfg, sender)
    if not from_addr:
        return {"ok": False, "message": "寄件者無信箱，且未設定系統預設寄件人"}
    dest = (to or "").strip() or from_addr
    today = dt.date.today()
    subject = "%s測試信（%s）" % (cfg.get("subject_prefix") or "", today.isoformat())
    body = "這是一封測試信，用來確認伺服器可連上公司 SMTP relay 並寄出。\n\n寄件者：%s\n收件者：%s\n（本信由弱點彙總系統發送）" % (from_addr, dest)
    port = int(cfg.get("smtp_port") or 25)
    try:
        srv = smtplib.SMTP(host, port, timeout=20)
        if cfg.get("use_tls"):
            srv.starttls()
        msg = _build_message(from_addr, dest, [], subject, body)
        if hooks is not None and hooks.on_send_start:
            hooks.on_send_start()
        srv.sendmail(from_addr, [dest], msg.as_string())
        try:
            srv.quit()
        except Exception:  # noqa: BLE001
            pass
        return {"ok": True, "message": "已寄出測試信至 %s" % dest}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "message": "寄送失敗：%s" % (str(e)[:200])}
