"""每週自動寄信排程（2026-10-27）。

原本 /api/send-weekly 的註解說「cron 每週一 08:00 跑」，但伺服器上其實沒有任何排程，從來沒自動寄過。
這裡改成 app 內建一條背景執行緒，每分鐘看一次時間，到點就寄兩種信（每個勾選的部門各自設定）：
  A. 盤點狀態週報 → 該部門的部門窗口（dept_admin，有信箱者；另加有開「每週週報」的本部門帳號）
  B. N 天內到期未修補催辦信（預設 60 天，含已逾期）→ 每位負責人一封（查無信箱 → 轉部門窗口）
  CC 依部門設定，兩種信都套。假日照寄（不做假日判斷）。

防重寄：寄之前先在 AppSetting 插一列 key="auto_mail_claim:<ISO 週>"（key 是 unique，
插入成功＝搶到本週，另一個執行緒／重啟後的程序插不進去就不寄）。
補寄：08:00 服務沒起來、12:00 前起來仍會寄；過了補寄時間就不寄，記一筆「漏寄」（每週只記一次）。
測試模式：所有信改寄到測試信箱（原收件人／CC 只寫在信件開頭），讓使用者可以先看一個真的週一再正式上線。

設定存 AppSetting key="auto_mail"（Super Admin 畫面編輯）；執行紀錄另存 key="auto_mail_state"，
避免「排程寫紀錄」和「使用者按儲存」互相覆蓋。
"""
from __future__ import annotations

import datetime as dt
import functools
import json
import logging
import os
import re
import smtplib
import threading
import time
import uuid
from contextlib import contextmanager
from types import SimpleNamespace
from typing import Callable, Optional

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session

from . import access, appsettings, config, mailer, mailrun, query, roles, security
from .db import is_busy, safe_error
from .logic import PROGRESS_RESCAN, SUBMIT_STALE
from .models import Finding, AppSetting, MailLog, MailRun, User

log = logging.getLogger("webvuln.automail")

KEY = "auto_mail"
STATE_KEY = "auto_mail_state"
CLAIM_PREFIX = "auto_mail_claim:"

KIND_INV, KIND_DUN = "inventory", "dunning"
KIND_LABEL = {KIND_INV: "盤點狀態週報", KIND_DUN: "到期未修補催辦"}
SCHED_USER = "(自動排程)"

DEFAULTS: dict = {
    "enabled": False,
    "weekday": 0,            # 0＝週一（Python weekday）
    "time": "08:00",
    "catchup_until": "12:00",
    "dunning_days": 60,
    "paused_week": "",       # ISO 週，如 2026-W44 → 該週不寄
    "departments": [],       # [{department, enabled, cc:[...], escalate_cc:[...], send_inventory, send_dunning}]
    "escalate_enabled": False,  # 啟用主管副本（總開關，預設關）：關著時正式寄送一律不副本主管；只能用專用動作開關（記稽核）
    "escalate_days": 14,     # 升級副本門檻：N 天內到期且沒填／已過預計完成日 → 副本主管（已逾期一律升級）；V2.109
    "alert_recipients": [],  # 告警收件人：排程寄送有失敗／略過／漏寄／中斷時寄一封告警（V2.109）
    "test_mode": False,      # 開＝排程寄送全部改寄 test_addresses
    "test_addresses": [],
    "enabled_at": None,      # 最近一次「開啟」的時間（判斷漏寄：開啟前的排程不算漏寄）
}
_EDITABLE = ("enabled", "weekday", "time", "catchup_until", "dunning_days", "paused_week",
             "departments", "test_mode", "test_addresses", "escalate_days", "alert_recipients")

_EMAIL_RE = re.compile(r"^[^@\s,;<>\"']+@[^@\s,;<>\"']+\.[^@\s,;<>\"']+$")
_HM_RE = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")
_WEEK_RE = re.compile(r"^\d{4}-W\d{2}$")


# ── 小工具 ──
def split_emails(v) -> list[str]:
    """逗號／分號／換行／空白分隔都收；去重保序。"""
    if v is None:
        return []
    if isinstance(v, (list, tuple)):
        parts = []
        for x in v:
            parts += split_emails(x) if isinstance(x, str) else []
    else:
        parts = [p.strip() for p in re.split(r"[,;\s]+", str(v)) if p.strip()]
    out = []
    for p in parts:
        if p not in out:
            out.append(p)
    return out


def _to_bool(v) -> bool:
    """"false"／"0"／"" 等字串要當 False（bool("false") 是 True；2026-10-27 獨立測試抓到）。"""
    if isinstance(v, str):
        return v.strip().lower() not in ("", "0", "false", "no", "off", "none", "null")
    return bool(v)


def check_emails(lst: list[str], field: str) -> list[str]:
    bad = [e for e in lst if not _EMAIL_RE.match(e)]
    if bad:
        raise ValueError("%s信箱格式不正確：%s" % (field, "、".join(bad[:5])))
    return lst


def _hm(s: str) -> int:
    m = _HM_RE.match(str(s or "").strip())
    if not m:
        raise ValueError("時間格式需為 HH:MM（例 08:00）：%s" % s)
    return int(m.group(1)) * 60 + int(m.group(2))


def iso_week(d: dt.date) -> str:
    y, w, _ = d.isocalendar()
    return "%d-W%02d" % (y, w)


def _sched_dt(cfg: dict, now: dt.datetime) -> dt.datetime:
    """now 所在 ISO 週的排程時間。"""
    monday = now.date() - dt.timedelta(days=now.weekday())
    m = _hm(cfg.get("time") or "08:00")
    d = monday + dt.timedelta(days=int(cfg.get("weekday") or 0))
    return dt.datetime.combine(d, dt.time(m // 60, m % 60))


def _window_end(cfg: dict, sched: dt.datetime) -> dt.datetime:
    m = _hm(cfg.get("catchup_until") or "12:00")
    return dt.datetime.combine(sched.date(), dt.time(m // 60, m % 60, 59))   # 12:00 那一分鐘內都算


# ── 設定 ──
# 整數欄位：(名稱, 下限, 上限)。bool、小數、文字一律不收（GPT 檢核 #9：True 會被 int() 當 1）
_INT_FIELDS = {"weekday": ("每週幾（0＝週一）", 0, 6), "dunning_days": ("催辦天數", 1, 365),
               "escalate_days": ("升級天數（0＝只有已逾期才升級）", 0, 365)}


def _strict_int(v):
    """只收真正的整數（int 或純數字字串）；其他回 None。"""
    if isinstance(v, bool):
        return None
    if isinstance(v, int):
        return v
    if isinstance(v, float):
        return int(v) if v.is_integer() else None
    if isinstance(v, str) and re.fullmatch(r"\s*-?\d+\s*", v):
        return int(v)
    return None


def _int_field(cfg: dict, k: str) -> int:
    label, lo, hi = _INT_FIELDS[k]
    n = _strict_int(cfg.get(k))
    if n is None or not lo <= n <= hi:
        raise ValueError("%s需為 %d～%d 的整數" % (label, lo, hi))
    return n


def get_settings(db: Session) -> dict:
    cfg = dict(DEFAULTS)
    saved = appsettings.get_json(db, KEY, {}) or {}
    if isinstance(saved, dict):
        cfg.update({k: saved[k] for k in saved if k in DEFAULTS})
    for k in _INT_FIELDS:   # 舊資料／手改壞掉的值 → 回預設，排程不因此掛掉
        try:
            cfg[k] = _int_field(cfg, k)
        except ValueError:
            log.warning("auto_mail 設定 %s=%r 不合法，改用預設 %r", k, cfg.get(k), DEFAULTS[k])
            cfg[k] = DEFAULTS[k]
    cfg["departments"] = list(cfg.get("departments") or [])
    cfg["test_addresses"] = split_emails(cfg.get("test_addresses"))
    cfg["alert_recipients"] = split_emails(cfg.get("alert_recipients"))
    cfg["escalate_enabled"] = _to_bool(cfg.get("escalate_enabled"))
    return cfg


def _clean_departments(db: Session, raw, prev: list) -> list[dict]:
    # 已存過的部門即使這次匯入沒有了也放行（不然改別的設定會被擋）；新加的部門才檢查存在
    known = set(query.departments(db)) | {d.get("department") for d in (prev or []) if isinstance(d, dict)}
    prev_map = {d.get("department"): d for d in (prev or []) if isinstance(d, dict)}
    out, seen = [], set()
    for d in (raw or []):
        if not isinstance(d, dict):
            continue
        name = str(d.get("department") or "").strip()
        if not name or name in seen:
            continue
        if name not in known:
            raise ValueError("部門不存在（最新匯入資料裡沒有）：%s" % name)
        seen.add(name)
        out.append({
            "department": name,
            "enabled": _to_bool(d.get("enabled")),
            "cc": _check_domain(db, check_emails(split_emails(d.get("cc")), "%s 的 CC " % name),
                                prev_map.get(name, {}).get("cc"), "%s 的 CC" % name),
            "escalate_cc": _check_domain(db, check_emails(split_emails(d.get("escalate_cc")), "%s 的升級副本（主管）" % name),
                                         prev_map.get(name, {}).get("escalate_cc"), "%s 的升級副本" % name),
            "send_inventory": _to_bool(d.get("send_inventory", True)),
            "send_dunning": _to_bool(d.get("send_dunning", True)),
            # 部門窗口（收件人，V2.113）：從名錄挑；跟帳號角色無關。沒帶 windows＝沿用；帶空清單＝清掉
            "windows": (_clean_windows(db, d.get("windows"), prev_map.get(name, {}).get("windows"))
                        if "windows" in d else list(prev_map.get(name, {}).get("windows") or [])),
            # CC／升級副本從名錄挑（V2.115）：存員編，寄送當下從名錄取信箱；手打欄（cc／escalate_cc）只留群組信箱
            "cc_people": (_clean_windows(db, d.get("cc_people"), prev_map.get(name, {}).get("cc_people"), "%s 的 CC" % name)
                          if "cc_people" in d else list(prev_map.get(name, {}).get("cc_people") or [])),
            "escalate_people": (_clean_windows(db, d.get("escalate_people"), prev_map.get(name, {}).get("escalate_people"),
                                               "%s 的升級副本" % name)
                                if "escalate_people" in d else list(prev_map.get(name, {}).get("escalate_people") or [])),
        })
    return out


def _check_domain(db: Session, lst: list, prev, label: str) -> list:
    """手打信箱也要符合「允許的公司網域」（有設才檢查；V2.116，Antigravity 檢核）。已存過的舊值放行，只擋新加的。"""
    from . import directory
    old = {str(x).lower() for x in (prev or [])}
    for e in lst:
        if e.lower() in old:
            continue
        err = directory.check_email_domain(db, e)
        if err:
            raise ValueError("%s %s：%s" % (label, e, err))
    return lst


def _clean_windows(db: Session, raw, prev=None, label: str = "部門窗口") -> list:
    from . import directory
    return directory.clean_windows(db, raw, prev, label)


def _people_plus(db: Session, people, typed) -> tuple[list, list]:
    """名錄挑的人（寄送當下取信箱）＋手打的群組信箱，去重。回 (信箱, 略過說明)。"""
    from . import directory
    em, notes = directory.people_emails(db, people)
    low = {e.lower() for e in em}
    for e in typed or []:
        if not isinstance(e, str) or not e.strip():
            continue
        e = e.strip()
        if e.lower() not in low:
            em.append(e)
            low.add(e.lower())
    return em, notes


def save_settings(db: Session, patch: dict, now: Optional[dt.datetime] = None) -> dict:
    """驗證後存檔；不合法丟 ValueError（端點轉 400）。"""
    now = now or dt.datetime.now()
    cur = get_settings(db)
    cfg = dict(cur)
    for k, v in (patch or {}).items():
        if k in _EDITABLE:
            cfg[k] = v
    cfg["enabled"] = _to_bool(cfg["enabled"])
    cfg["test_mode"] = _to_bool(cfg["test_mode"])
    cfg["weekday"] = _int_field(cfg, "weekday")
    t, c = _hm(cfg["time"]), _hm(cfg["catchup_until"])
    if c < t:
        raise ValueError("補寄截止時間不能早於寄送時間")
    cfg["time"] = "%02d:%02d" % (t // 60, t % 60)
    cfg["catchup_until"] = "%02d:%02d" % (c // 60, c % 60)
    cfg["dunning_days"] = _int_field(cfg, "dunning_days")
    pw = str(cfg.get("paused_week") or "").strip()
    if pw and not _WEEK_RE.match(pw):
        raise ValueError("暫停週格式需為 YYYY-Www（例 2026-W44）")
    cfg["paused_week"] = pw
    cfg["departments"] = _clean_departments(db, cfg.get("departments"), cur.get("departments"))
    if cfg.get("escalate_days") in (None, ""):
        cfg["escalate_days"] = DEFAULTS["escalate_days"]
    cfg["escalate_days"] = _int_field(cfg, "escalate_days")
    cfg["alert_recipients"] = check_emails(split_emails(cfg.get("alert_recipients")), "告警收件人")
    cfg["test_addresses"] = check_emails(split_emails(cfg.get("test_addresses")), "測試模式收件")
    if cfg["test_mode"] and not cfg["test_addresses"]:
        raise ValueError("測試模式需填至少一個測試收件信箱")
    if cfg["enabled"] and not cur.get("enabled"):
        cfg["enabled_at"] = now.isoformat(timespec="seconds")
    clean = {k: cfg[k] for k in DEFAULTS}
    appsettings.set_json(db, KEY, clean)
    return clean


def set_escalate_enabled(db: Session, on: bool) -> dict:
    """「啟用主管副本」總開關：只能用這支（專用端點、要確認、記稽核），一般「儲存設定」改不到。"""
    cur = get_settings(db)
    cur["escalate_enabled"] = bool(on)
    clean = {k: cur[k] for k in DEFAULTS}
    appsettings.set_json(db, KEY, clean)
    return clean


def get_state(db: Session) -> dict:
    st = appsettings.get_json(db, STATE_KEY, {}) or {}
    if not isinstance(st, dict):
        st = {}
    return {"last_run": st.get("last_run"), "history": list(st.get("history") or []),
            "missed": list(st.get("missed") or []), "alerts": list(st.get("alerts") or [])}


def _push_state(db: Session, run: Optional[dict] = None, missed: Optional[dict] = None,
                set_last: bool = True, alert: Optional[dict] = None) -> None:
    st = get_state(db)
    if alert is not None:
        st["alerts"] = ([alert] + st["alerts"])[:30]
    if run is not None:
        if set_last:
            st["last_run"] = run
        st["history"] = ([run] + st["history"])[:30]
    if missed is not None:
        st["missed"] = ([missed] + st["missed"])[:30]
    appsettings.set_json(db, STATE_KEY, st)


# ── 本週認領（防重寄）──
RETRY_EVERY = dt.timedelta(minutes=10)      # SMTP 整批寄不出時，補寄截止前每 10 分鐘重試一次
STALE_RUNNING = dt.timedelta(minutes=30)    # 「寄送中」超過 30 分鐘＝程序中途死掉，標中斷（不自動重寄）


def _claim_raw(db: Session, week: str) -> Optional[str]:
    # 只取欄位值：整列 ORM 物件會留在 session 裡（expire_on_commit=False），讀到別人改之前的舊值
    v = db.execute(select(AppSetting.value).where(AppSetting.key == CLAIM_PREFIX + week)).scalar()
    try:
        v = json.loads(v) if v else None
    except ValueError:
        return None
    return v if isinstance(v, str) else None


def _claim_parts(raw: Optional[str]) -> tuple:
    """"retry|2026-10-26T08:00:00" → ("retry", datetime)；沒帶時間 → (status, None)。"""
    if not raw:
        return None, None
    st, _, ts = raw.partition("|")
    try:
        return st, (dt.datetime.fromisoformat(ts) if ts else None)
    except ValueError:
        return st, None


def _stamp(status: str, at: Optional[dt.datetime]) -> str:
    return status + ("|" + at.isoformat(timespec="seconds") if at else "")


def claim_status(db: Session, week: str) -> Optional[str]:
    return _claim_parts(_claim_raw(db, week))[0]


def try_claim(db: Session, week: str, status: str, at: Optional[dt.datetime] = None,
              commit: bool = True) -> bool:
    """插入認領列；key unique → 同一週只有一個能插成功（跨執行緒、跨重啟都成立）。
    commit=False＝併入呼叫者的交易（開輪用）；插不進時整個交易一起 rollback。"""
    import json as _json
    db.add(AppSetting(key=CLAIM_PREFIX + week, value=_json.dumps(_stamp(status, at), ensure_ascii=False)))
    try:
        db.flush()
        if commit:
            db.commit()
        return True
    except IntegrityError:
        db.rollback()
        return False


def _cas_claim(db: Session, week: str, old_raw: str, new_raw: str, commit: bool = True) -> bool:
    """compare-and-set（old_raw／new_raw 為完整值，含時間戳）：只有目前是 old 才改成 new。
    commit=False＝併入呼叫者的交易。"""
    import json as _json
    r = db.execute(update(AppSetting).where(AppSetting.key == CLAIM_PREFIX + week,
                                            AppSetting.value == _json.dumps(old_raw, ensure_ascii=False))
                   .values(value=_json.dumps(new_raw, ensure_ascii=False)))
    if commit:
        db.commit()
    return (r.rowcount or 0) == 1


# ── 排程判斷（純函式，測試直接打）──
def decide(cfg: dict, now: dt.datetime, claimed: Optional[str]) -> tuple[str, str]:
    """回 (動作, 理由)。動作：send＝現在寄；missed＝記漏寄；idle＝不動。"""
    if not cfg.get("enabled"):
        return "idle", "未啟用"
    week = iso_week(now.date())
    if (cfg.get("paused_week") or "") == week:
        return "idle", "本週已暫停"
    if claimed:
        return "idle", "本週已處理（%s）" % claimed
    sched = _sched_dt(cfg, now)
    if now < sched:
        return "idle", "還沒到寄送時間"
    if now <= _window_end(cfg, sched):
        return "send", "到點寄送" if now < sched + dt.timedelta(minutes=5) else "補寄（服務晚啟動）"
    ea = cfg.get("enabled_at")
    if ea:
        try:
            if dt.datetime.fromisoformat(ea) > sched:
                return "idle", "本週排程時間之後才開啟，不算漏寄"
        except ValueError:
            pass
    return "missed", "已過補寄截止 %s，本週未寄出" % (cfg.get("catchup_until") or "")


def next_run(db: Session, cfg: dict, now: dt.datetime) -> Optional[str]:
    if not cfg.get("enabled"):
        return None
    for k in range(0, 4):
        base = now + dt.timedelta(days=7 * k)
        sched = _sched_dt(cfg, base)
        week = iso_week(sched.date())
        if (cfg.get("paused_week") or "") == week:
            continue
        if k == 0:
            if claim_status(db, week) or now > _window_end(cfg, sched):
                continue
            return max(sched, now).isoformat(timespec="minutes")
        return sched.isoformat(timespec="minutes")
    return None


# ── 範圍 ──
@contextmanager
def _full_scope():
    """寄信內容一律是整個部門：暫時清掉 ?sheet= 的 SHEET_SCOPE 與登入者的 VIEW_SCOPE（2026-10-27）。"""
    t1 = query.SHEET_SCOPE.set(None)
    t2 = query.VIEW_SCOPE.set(None)
    try:
        yield
    finally:
        query.VIEW_SCOPE.reset(t2)
        query.SHEET_SCOPE.reset(t1)


def _scoped(fn):
    @functools.wraps(fn)
    def wrap(*a, **kw):
        with _full_scope():
            return fn(*a, **kw)
    return wrap


# ── 組信 ──
def _dept_entries(cfg: dict, departments: Optional[list] = None, force: bool = False) -> list[dict]:
    """要寄的部門設定。departments 指定＝只取這些；force＝沒勾選／不在設定裡的也算（測試用，兩種信都寄）。"""
    entries = {d["department"]: d for d in (cfg.get("departments") or []) if isinstance(d, dict)}
    if departments is None:
        return [d for d in entries.values() if d.get("enabled")]
    out = []
    for name in departments:
        d = entries.get(name)
        if d and (d.get("enabled") or force):
            out.append(dict(d, send_inventory=True, send_dunning=True) if force else d)
        elif force:
            out.append({"department": name, "enabled": True, "cc": [], "escalate_cc": [], "send_inventory": True,
                        "send_dunning": True})
    return out


def _inventory_recipients_ex(db: Session, dept: str, windows: Optional[list] = None) -> tuple[list, str, list]:
    """盤點週報收件人（V2.113）：①設定的部門窗口（名錄）②部門窗口角色帳號（舊）＋本部門有開「每週週報」的帳號。
    回 (信箱, 依據, 略過說明)。"""
    from . import directory
    out, rule, notes = directory.dept_windows(db, dept, windows)
    out, notes = list(out), list(notes)
    rows = db.execute(select(User).where(User.department == dept, User.is_active.is_(True))).scalars().all()
    extra = False
    for u in rows:
        em = (u.email or "").strip()
        if em and u.weekly_report and em not in out:
            if not access.perm_for(db, u).can_send:   # 寄送當下的角色為準
                notes.append("%s：目前角色不能收部門週報，略過" % (u.display_name or u.username))
                continue
            why = directory.disabled_reason(db, u)   # 開週報的人：名錄顯示停用 → 排除
            if why:
                notes.append(why + "，略過")
                continue
            out.append(em)
            extra = True
    if extra:
        rule = (rule + "＋開週報的帳號") if rule else "開週報的帳號"
    return out, rule, notes


def _inventory_recipients(db: Session, dept: str) -> list[str]:
    return _inventory_recipients_ex(db, dept)[0]


def _due_text(r: dict, today: dt.date) -> str:
    od = r.get("overdue_days")
    if od is None:
        return ""
    if od > 0:
        return "逾期 %d 天" % od
    if od == 0:
        return "今天到期"
    return "剩 %d 天" % (-od)


def _progress_text(r: dict) -> str:
    if r.get("submitted"):
        n = r.get("submit_days")
        if r.get("progress_state") == SUBMIT_STALE:
            return "送審逾時（%s，已 %s 天未核准）" % (r.get("progress") or "送審中", n if n is not None else "?")
        return "送審中（等核准）%s" % ("，已 %d 天" % n if n is not None else "")
    p = r.get("progress") or ""
    if not p:
        return "未回報"
    from .logic import progress_display
    txt = progress_display(p) + ("（%s）" % r["progress_state"] if r.get("progress_state") else "")
    if p == PROGRESS_RESCAN:   # 結案申請中：球還在我方（V2.109 使用者確認）
        txt += "；%s" % RESCAN_HINT
    return txt


RESCAN_HINT = "已申請結案（等資安複掃）；若資安在到期日前未完成複掃，請先申請續展延／例外"
NODUE_TEXT = "目前無法計算剩餘天數，請向資安確認到期日"


# ── 催辦對象規則（V2.109「不掉球、提前通知」）──
def waiting_on_security(r: dict) -> bool:
    """「等資安處理（我方已送件）」：承辦已標展延送審中／例外送審中、資安還沒核准（apply_bucket＝送審中）。

    使用者 2026-11-23：送審中＝我方已做完，只是資安還沒更新 Excel。所以：
      · 負責人催辦信不列（即使已逾期），也不因此副本主管；
      · 改列在部門窗口盤點週報「等資安處理（我方已送件）」段落，僅供參考（窗口不需處理）；
      · 未結數字照算（跟資安 Excel 對得上）。
    結案申請中（等複掃）目前仍催負責人；之後要一起排除，改這一支即可。"""
    b = r.get("apply_bucket", query.BUCKET_SUB if r.get("submitted") else None)
    return b == query.BUCKET_SUB or bool(r.get("submitted"))


# 催辦分段（單一分類，GPT 檢核 #5）：每列只會落在一段；送審中優先
SEC_WAITING, SEC_DUE, SEC_NODUE = "waiting", "due", "nodue"


def dunning_section(r: dict, days: int) -> Optional[str]:
    """一列未結弱點在催辦信的哪一段：waiting（等資安處理，不催）／due（N 天內到期，含已逾期）／
    nodue（缺期限・待確認）／None（還不急，不寄）。"""
    if waiting_on_security(r):
        return SEC_WAITING
    if r.get("apply_bucket") == query.BUCKET_NODUE:
        return SEC_NODUE
    od = _as_int(r.get("overdue_days"))
    if od is None:
        return None
    return SEC_DUE if -od <= days else None


def _as_int(v) -> Optional[int]:
    if v is None or isinstance(v, bool):
        return None
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def _as_date(v) -> Optional[dt.date]:
    """date／datetime／ISO 字串都收；壞值丟 ValueError（呼叫端記 log 後略過）。"""
    if v is None or v == "":
        return None
    if isinstance(v, dt.datetime):
        return v.date()
    if isinstance(v, dt.date):
        return v
    return dt.date.fromisoformat(str(v).strip()[:10])


def is_escalation(it: dict, today: dt.date, days: int) -> bool:
    """升級項目（副本主管）：已逾期；或 days 天內到期（今天到期也算）且沒填預計完成日、或預計完成日已過。
    days=0＝只有已逾期才升級（今天到期不算）。缺期限的列沒有到期日，不算升級。
    預計完成日是壞值 → 記 log、這一條不判升級（已逾期照升），不讓整輪掛掉。"""
    od = _as_int(it.get("overdue_days"))
    if od is None:
        return False
    if od > 0:
        return True
    if days <= 0 or -od > days:
        return False
    try:
        td = _as_date(it.get("target_date"))
    except (TypeError, ValueError):
        log.warning("auto_mail 預計完成日格式不對，略過升級判斷：%r（%s）", it.get("target_date"), it.get("host"))
        return False
    return td is None or td < today


LIST_CAP = 30   # 盤點週報每段最多列幾筆（其餘請上系統看）


def _inventory_attention(rep: dict) -> dict:
    """盤點週報給窗口「要追的」三段：我方已逾期、缺期限・待確認、等資安處理（我方已送件）。
    取 weekly_report 同一份清單，數字與系統畫面同口徑。"""
    # 一律看每列自己的 apply_bucket（同一套分類；不用 id 比對，id 空的列也不會被併掉）
    sub = rep.get("submitted_list") or []
    own_overdue = [d for d in (rep.get("overdue_list") or []) if d.get("apply_bucket") != query.BUCKET_SUB]
    nodue = [d for d in (rep.get("no_due_list") or []) if d.get("apply_bucket") != query.BUCKET_SUB]
    sub_overdue = [d for d in sub if (d.get("overdue_days") or 0) > 0]
    sub_stale = [d for d in sub if d.get("progress_state") == SUBMIT_STALE]
    return {"own_overdue": own_overdue, "nodue": nodue, "waiting": sub,
            "waiting_overdue": len(sub_overdue), "waiting_stale": len(sub_stale), "cap": LIST_CAP}


def _dunning_subject(prefix: str, owner: str, days: int, n_due: int, n_nodue: int, today: dt.date) -> str:
    parts = []
    if n_due or not n_nodue:
        parts.append("%d 天內到期（含已逾期）未修補 %d 筆" % (days, n_due))
    if n_nodue:
        parts.append("期限待確認 %d 筆" % n_nodue)
    return "%s%s 弱點 %s（%s）" % (prefix, owner, "、".join(parts), today.isoformat())


def build_jobs(db: Session, cfg: dict, email_cfg: dict, today: dt.date,
               departments: Optional[list] = None, force: bool = False) -> list[dict]:
    """產生要寄的每一封（不寄）。順序＝部門設定順序；部門內先盤點週報、再催辦（依筆數多到少）。"""
    prefix = email_cfg.get("subject_prefix") or ""
    site_url = (email_cfg.get("site_url") or "").strip()
    days = int(cfg.get("dunning_days") or 60)
    esc_on = bool(cfg.get("escalate_enabled"))
    esc_days = int(cfg.get("escalate_days") if cfg.get("escalate_days") is not None else 14)
    jobs: list[dict] = []
    for ent in _dept_entries(cfg, departments, force):
        dept = ent["department"]
        cc_cfg, cc_notes = _people_plus(db, ent.get("cc_people"), ent.get("cc"))
        if ent.get("send_inventory"):
            rep = query.weekly_report(db, department=dept, today=today, with_apply_stats=False)
            try:   # 與上次匯入比較；失敗不擋寄信（同 send_weekly）
                from . import changes
                rep["compare"] = changes.compare(db, department=dept, today=today)
            except Exception:  # noqa: BLE001
                rep["compare"] = None
            att = rep["attention"] = _inventory_attention(rep)
            to, inv_rule, inv_notes = _inventory_recipients_ex(db, dept, ent.get("windows") or [])
            mode, reason = "send", ""
            if not to:
                gf = (email_cfg.get("global_fallback") or "").strip()
                if gf:
                    to, mode, reason, inv_rule = [gf], "fallback", "此部門無窗口信箱，轉系統預設", "系統預設"
                else:
                    mode, reason, inv_rule = "skip", "此部門無窗口信箱", "寄不出"
            if inv_notes:
                reason = "；".join(([reason] if reason else []) + inv_notes)
            need, sub, app_ = rep.get("need_apply_count", 0), rep.get("submitted_count", 0), rep.get("applied_count", 0)
            nodue = rep.get("no_due_count", 0)
            univ = rep.get("apply_universe", need + sub + app_ + nodue)   # 備援加總含缺期限（GPT 檢核 #11）
            metrics = [
                ["未結", rep.get("unresolved", 0)], ["已逾期", rep.get("overdue", 0)],
                ["　我方已逾期（不含送審中）", len(att["own_overdue"])],
                ["缺期限・待確認（請向資安確認到期日）", len(att["nodue"])],
                ["等資安處理（我方已送件）", len(att["waiting"])],
                ["　其中已逾期", att["waiting_overdue"]], ["　其中送審逾時", att["waiting_stale"]],
                ["近期到期（30天）", rep.get("soon", 0)], ["需申請", univ],
                ["　應申請未申請", need], ["　送審中（等核准）", sub], ["　已核准", app_],
                ["　缺期限・待確認", nodue],
                ["暫無需申請", max(0, rep.get("unresolved", 0) - univ)],
                ["送審逾時", rep.get("submitted_stale_count", 0)],
                ["待追查", (rep.get("progress") or {}).get("flagged", 0)],
                ["資安已確認待 Excel 更新", rep.get("sec_confirmed_count", 0)],   # 2026-10-28：已從上面各數字扣掉
                ["　其中超過 %s 天" % rep.get("confirm_stale_days", 14), rep.get("sec_confirmed_stale_count", 0)],
            ]
            jobs.append({
                "department": dept, "kind": KIND_INV, "kind_label": KIND_LABEL[KIND_INV],
                "label": "%s 部門窗口" % dept, "to": to, "cc": [c for c in cc_cfg if c not in to],
                "final_to": list(to), "final_cc": [c for c in cc_cfg if c not in to], "to_rule": inv_rule,
                "final_to_reason": inv_rule + (("（%s）" % "；".join(inv_notes)) if inv_notes else ""),
                "final_cc_reason": ("部門設定的 CC" if cc_cfg else "無") + (("（%s）" % "；".join(cc_notes)) if cc_notes else ""),
                "mode": mode, "reason": reason, "count": rep.get("unresolved", 0),
                "subject": "%s%s 弱點盤點狀態週報（%s）" % (prefix, dept, today.isoformat()),
                "body": mailer.inventory_body(rep, dept, site_url, today),
                "metrics": metrics, "items": [],
            })
        if ent.get("send_dunning"):
            # 我方待辦＝N 天內到期（含已逾期）＋缺期限・待確認；送審中（等資安處理）一律不催負責人。
            # 同一份未結清單、每列只分一次段（dunning_section），不會同時出現在兩段（GPT 檢核 #5／#8）
            esc_cc, _esc_notes = _people_plus(db, ent.get("escalate_people"), ent.get("escalate_cc"))
            by_owner: dict[str, list] = {}
            for r in query.find(db, department=dept, today=today):
                sec = dunning_section(r, days)
                if sec not in (SEC_DUE, SEC_NODUE):
                    continue
                by_owner.setdefault((r.get("owner") or "").strip() or "（未指定）", []).append((sec, r))
            djobs = []
            for owner, rs in by_owner.items():
                rs.sort(key=lambda x: (x[0] != SEC_DUE, str(x[1].get("effective_due") or "9999"), str(x[1].get("host") or "")))
                items = []
                for sec, r in rs:
                    try:
                        it = {"host": r.get("host"), "name": r.get("name"), "severity": r.get("severity"),
                              "sheet_key": r.get("sheet_key"),
                              "effective_due": r.get("effective_due"), "overdue_days": r.get("overdue_days"),
                              "target_date": r.get("target_date"), "section": sec,
                              "due_text": _due_text(r, today) if sec == SEC_DUE else NODUE_TEXT,
                              "progress_text": _progress_text(r)}
                        it["escalate"] = sec == SEC_DUE and is_escalation(it, today, esc_days)
                    except Exception as e:  # noqa: BLE001 - 單列資料怪不擋整輪（記 log 略過該列）
                        log.error("auto_mail 組催辦項目失敗，略過：%s（%s）", r.get("host"), safe_error(e))
                        continue
                    items.append(it)
                if not items:
                    continue
                n_due = sum(1 for it in items if it["section"] == SEC_DUE)
                n_esc = sum(1 for it in items if it["escalate"])
                emps = {getattr(db.get(Finding, r["id"]), "owner_emp", None) if r.get("id") else None for _s, r in rs}   # W18：同一人才直寄
                rr = mailer.resolve_recipients(db, owner, dept, email_cfg, ent.get("windows") or [],
                                               next(iter(emps)) if len(emps) == 1 else None)
                to, mode, reason, ident, to_rule = list(rr["to"]), rr["mode"], rr["reason"], rr["ident"], rr["rule"]
                if rr["notes"]:
                    reason = "；".join(([reason] if reason else []) + rr["notes"])
                _to_low = {x.lower() for x in to}
                cc = [c for c in cc_cfg if c.lower() not in _to_low]
                # 升級副本對象（V2.111）：負責人自己的 AD 主管優先；沒有才用部門設定的升級副本。
                # 主管只取「收件人本人那一筆帳號」上的（To 轉窗口時不用名字去猜主管）
                mgr_name, mgr_mail = ((ident["manager_name"], ident["manager_email"])
                                      if mode == "send" and owner != "（未指定）" else (None, None))
                owner_esc = [mgr_mail] if mgr_mail else esc_cc
                esc_src = "ad" if mgr_mail else "dept"
                _cc_low = {x.lower() for x in cc}
                esc_would = [c for c in owner_esc if c.lower() not in _to_low and c.lower() not in _cc_low] if n_esc else []   # 開關打開時會副本的主管
                esc_applied = esc_would if esc_on else []
                cc += esc_applied
                # 應升級但沒人收：部門沒設主管、或這封根本寄不出（查無信箱）→ 預覽標示、告警列出（GPT 檢核 #6）
                # 主管副本總開關還沒開 → 只在預覽標示，不告警（使用者刻意還沒開）
                esc_missing, esc_note = "", ""
                if n_esc and not esc_on:
                    esc_note = ESC_OFF_TEXT + (("；且設定的主管都寄不到（%s）" % "；".join(_esc_notes)) if (not owner_esc and _esc_notes)
                                               else ("；且此部門未設定主管" if not owner_esc else ""))
                elif n_esc and not owner_esc:
                    esc_missing = ("應升級但設定的主管都寄不到（%s）" % "；".join(_esc_notes)) if _esc_notes else "應升級但未設定主管"
                elif n_esc and (mode == "skip" or not to):
                    esc_missing = "應升級但此信寄不出（%s）" % (reason or "查無信箱")
                # 最後 To／CC＋原因（預覽用，V2.111）
                to_why = ("寄不出（%s）" % (reason or "查無信箱")) if (mode == "skip" or not to) else (
                    to_rule if mode == "send" else "轉窗口［%s］（%s）" % (to_rule, reason))
                if not n_esc:
                    cc_why = "無升級項目"
                elif not owner_esc:
                    cc_why = "應升級但無主管可副本"
                elif not esc_on:
                    cc_why = "開關關閉僅預覽（%s：%s）" % ("AD 主管" if esc_src == "ad" else "部門設定", "、".join(owner_esc))
                else:
                    cc_why = "AD 主管" if esc_src == "ad" else "部門設定"
                _cc_skip = cc_notes + (_esc_notes if esc_src == "dept" and n_esc else [])
                if _cc_skip:   # 名錄挑的 CC／主管停用或查無：寫進原因，不要被當成「沒設定」（審查 #13）
                    cc_why += "（%s）" % "；".join(_cc_skip)
                body_args = (owner, items, today, days, site_url, reason if mode == "fallback" else "")
                djobs.append({
                    "department": dept, "kind": KIND_DUN, "kind_label": KIND_LABEL[KIND_DUN],
                    "label": owner, "to": to, "cc": cc,
                    "mode": mode, "reason": reason, "count": len(items),
                    "due_count": n_due, "nodue_count": len(items) - n_due,
                    "escalate_count": n_esc, "escalate_cc": esc_applied, "escalate_missing": esc_missing,
                    "escalate_would_cc": esc_would, "escalate_note": esc_note,
                    "ad_manager": ({"name": mgr_name or "", "email": mgr_mail} if mgr_mail else None),
                    "escalate_source": esc_src,
                    "final_to": list(to), "final_cc": list(cc), "final_to_reason": to_why, "final_cc_reason": cc_why,
                    "to_rule": to_rule,
                    "subject": _dunning_subject(prefix, owner, days, n_due, len(items) - n_due, today),
                    "body": mailer.dunning_body(*body_args, escalate_cc=esc_applied, escalate_days=esc_days),
                    # 測試寄送走「主管副本已開」的版本（收件人一律改寄測試信箱），讓使用者開之前先驗證
                    "test_body": mailer.dunning_body(*body_args, escalate_cc=esc_would, escalate_days=esc_days),
                    "metrics": [], "items": items,
                })
            djobs.sort(key=lambda j: (-j["count"], j["label"]))
            jobs += djobs
    for i, j in enumerate(jobs, 1):
        j["no"] = i
    return jobs


# ── 寄送 ──
ESC_OFF_TEXT = "主管副本尚未啟用（測試通過後再開）"


def _test_header(job: dict) -> str:
    to = "、".join(job.get("to") or []) or "（無，正式寄送時會略過：%s）" % (job.get("reason") or "查無信箱")
    cc = "、".join(job.get("cc") or []) or "（無）"
    pend = [c for c in (job.get("escalate_would_cc") or []) if c not in (job.get("cc") or [])]
    extra = ("\n[測試] 主管副本（%s）：%s" % (ESC_OFF_TEXT, "、".join(pend))) if pend else ""
    return ("[測試] 正式寄送時：收件人 %s；CC %s%s\n"
            "（這是測試信，只寄到測試信箱；正式收件人沒有收到）\n%s\n\n" % (to, cc, extra, "─" * 30))


def refused_text(refused) -> str:
    try:
        return ("部分收件人被拒：" + "、".join(sorted(str(k) for k in dict(refused))))[:200]
    except Exception:  # noqa: BLE001
        return "部分收件人被拒"


def _item_key(job: dict) -> str:
    return "%s｜%s｜%s" % (job["department"], job["kind"], job["label"])


def _compose(from_addr: str, to: str, cc: list, subject: str, body: str) -> str:
    return mailer._build_message(from_addr, to, cc, subject, body).as_string()


def _prepare(email_cfg: dict, jobs: list[dict], redirect: Optional[list] = None,
             include_skipped: bool = False) -> tuple:
    """組好的 jobs → (開輪要寫的逐封列, {item_key: 信}, 整批設定錯誤或 None, {item_key: job})。只讀不寫。
    redirect 給值＝測試：全部改寄這些信箱、原收件人／CC 不寄、主旨加 [測試]。
    include_skipped（只在測試）＝正式會略過的信也寄一份到測試信箱看內容。"""
    from_addr = (email_cfg.get("from_default") or "").strip()
    host = (email_cfg.get("smtp_host") or "").strip()
    test = redirect is not None   # 空清單也算測試（絕不退回正式寄送；2026-10-27）
    bcc = [] if test else split_emails(email_cfg.get("copy_to"))   # 總備份可多個信箱
    items, mails, meta = [], {}, {}
    for job in jobs:
        key = _item_key(job)
        meta[key] = job
        skip = job.get("mode") == "skip" or not job.get("to")
        row = {"item_key": key, "owner": "%s｜%s" % (KIND_LABEL[job["kind"]], job["label"]),
               "mode": "test" if test else ("skip" if skip else job["kind"]), "count": int(job.get("count") or 0)}
        if skip and not (test and include_skipped):
            items.append(mailrun.Item(status="skip", to=", ".join(job.get("to") or []),
                                      error=job.get("reason") or "查無信箱", **row))
            continue
        if test:
            to, cc = list(redirect), []
            subject = "[測試]" + job["subject"]
            body = _test_header(job) + (job.get("test_body") or job["body"])
        else:
            to, cc = list(job["to"]), list(job["cc"])
            subject, body = job["subject"], job["body"]
        envelope = to + [c for c in cc if c not in to]
        envelope += [b for b in bcc if b not in envelope]
        items.append(mailrun.Item(to=", ".join(to), cc=", ".join(cc), **row))
        mails[key] = mailrun.Mail(from_addr, envelope,
                                  functools.partial(_compose, from_addr, ", ".join(to), cc, subject, body))
    error = None
    if test and not redirect:
        error = "測試模式沒有測試收件信箱，未寄出（不會改寄正式收件人）"
    elif not test and not email_cfg.get("enabled"):
        error = "Email 設定未啟用寄信（Email／SMTP 設定 → 啟用），未寄出"
    elif not host or not from_addr:
        error = "尚未設定 SMTP 主機或系統預設寄件人（from_default）"
    return items, mails, error, meta


def _smtp_connect(email_cfg: dict) -> Callable:
    def connect():
        srv = smtplib.SMTP((email_cfg.get("smtp_host") or "").strip(), int(email_cfg.get("smtp_port") or 25),
                           timeout=20)
        if email_cfg.get("use_tls"):
            srv.starttls()
        return srv
    return connect


def _clock(start: dt.datetime) -> Callable[[], dt.datetime]:
    """寄送中的時鐘：本次呼叫的 now 加上實際經過時間（心跳要會往前走）。以 10 秒為格，停滯門檻是 30 分。"""
    t0 = time.monotonic()
    return lambda: start + dt.timedelta(seconds=int((time.monotonic() - t0) // 10 * 10))


class SendHooks:
    """端點傳進來追蹤本次請求進度（設計 2.3）：開輪已提交、第一次 sendmail 之前、記憶體筆數。"""

    def __init__(self, on_opened: Optional[Callable[[int], None]] = None,
                 on_send_start: Optional[Callable[[], None]] = None, progress: Optional[dict] = None):
        self.on_opened, self.on_send_start = on_opened, on_send_start
        self.progress = {} if progress is None else progress

    def opened(self, run_id: int) -> None:
        if self.on_opened:
            self.on_opened(run_id)


def _send(db: Session, opened, mails: dict, email_cfg: dict, config_error: Optional[str], now: dt.datetime,
          hooks: SendHooks) -> None:
    mailrun.send_run(db, opened, mails, _smtp_connect(email_cfg), clock=_clock(now), config_error=config_error,
                     on_send_start=hooks.on_send_start, progress=hooks.progress)


def _quietly(db: Session, what: str, fn: Callable):
    """寄送結果已定案後的附屬寫入：各自獨立，失敗只記 log，不改變寄送結果（設計 2.2 步驟 5）。"""
    try:
        return fn()
    except Exception as e:  # noqa: BLE001
        db.rollback()
        log.error("auto mail %s failed：%s", what, safe_error(e))
        return None


# ── 輪次讀取（只讀，不取鎖、不對帳）──
def _run_row(db: Session, run_id: int):
    return db.execute(select(MailRun.__table__).where(MailRun.id == run_id)).one_or_none()


def _run_items(db: Session, run_id: int) -> list:
    """逐封列。已知但遇忙沒寫進去的寄後結果疊上去（查詢、409、告警的數字要跟 503 一致）。"""
    rows = db.execute(select(MailLog.__table__).where(MailLog.run_id == run_id).order_by(MailLog.id)).all()
    known = mailrun.unsaved(db, run_id)
    if not known:
        return rows
    return [SimpleNamespace(**{**r._mapping, "status": known[r.id].status, "error": known[r.id].error})
            if r.status == "sending" and r.id in known else r for r in rows]


def _chain_states(db: Session, root_id: int) -> list:
    rows = db.execute(select(MailRun.id, MailLog.item_key, MailLog.status, MailRun.status, MailLog.id)
                      .join(MailLog, MailLog.run_id == MailRun.id).where(MailRun.root_run_id == root_id)).all()
    known = {r: mailrun.unsaved(db, r) for r in {row[0] for row in rows}}
    return [(r, k, known[r][i].status if s == "sending" and i in known[r] else s, rs == "sending")
            for r, k, s, rs, i in rows]


def _tally(statuses, active: bool) -> dict:
    """單輪筆數，各類互不重複、加總＝總封數（failed 不含 partial）；進行中輪的 sending 另列寄送中（in_flight），停下來的輪算不確定。"""
    n = {k: 0 for k in ("sent", "failed", "partial", "skipped", "pending", "uncertain", "in_flight")}
    for st in statuses:
        if st in ("ok", "confirmed"):
            n["sent"] += 1
        elif st in ("failed", "partial"):
            n[st] += 1
        elif st == "skip":
            n["skipped"] += 1
        elif st == "uncertain" or (st == "sending" and not active):
            n["uncertain"] += 1
        elif st == "sending":
            n["in_flight"] += 1
        else:
            n["pending"] += 1
    return n


def _split_key(item_key: str) -> tuple:
    dept, kind, label = (str(item_key or "").split("｜", 2) + ["", ""])[:3]
    return dept, kind, label


def _by_dept(items: list) -> dict:
    out: dict = {}
    for r in items:
        dept, kind, _label = _split_key(r.item_key)
        key = {"ok": "sent", "confirmed": "sent", "skip": "skipped", "failed": "failed",
               "partial": "partial"}.get(r.status)
        k = out.setdefault(dept, {}).setdefault(kind, {"sent": 0, "failed": 0, "partial": 0, "skipped": 0})
        if key:
            k[key] += 1
    return out


def _is_stale(at: Optional[dt.datetime], now: dt.datetime) -> bool:
    return at is not None and now - at > STALE_RUNNING


def _active(run, now: dt.datetime) -> bool:
    """這一輪是否還在寄。停滯（程序中途停掉、還沒對帳）不算：寄到一半那封要算不確定（設計 2.7）。"""
    return run.status == "sending" and not _is_stale(run.heartbeat_at, now)


def run_summary(db: Session, run, now: dt.datetime, items: Optional[list] = None) -> dict:
    """輪摘要（設計 2.11）。run＝mail_run 的一列。"""
    items = _run_items(db, run.id) if items is None else items
    n = _tally([r.status for r in items], _active(run, now))
    chain = list(mailrun.best_states(_chain_states(db, run.root_run_id)).values())
    incomplete = ("pending" in chain or "uncertain" in chain
                  or bool(run.error_kind and "sent" not in chain))
    error = next((r.error or "" for r in items if r.status == "failed"), "") if run.error_kind else ""
    by = [{"department": d, "kind": k, "kind_label": KIND_LABEL.get(k, k), **v}
          for d, kinds in _by_dept(items).items() for k, v in kinds.items()]
    return {"run_id": run.id, "kind": run.kind, "week": run.week,
            "at": run.created_at.isoformat(timespec="seconds"), "trigger": run.trigger, "by": run.by_user,
            "test_mode": bool(run.test_mode), "run_status": run.status, "incomplete": incomplete,
            "is_stale": run.status == "sending" and _is_stale(run.heartbeat_at, now),
            "can_new_request": (run.status in ("done", "aborted")
                                and n["sent"] + n["partial"] + n["uncertain"] == 0),
            "fallback": 0, "error": error, "summary": by, **n}


def last_auto_run_id(db: Session) -> Optional[int]:
    return db.execute(select(MailRun.id).where(MailRun.kind == "auto").order_by(MailRun.id.desc()).limit(1)).scalar()


def _result(db: Session, run_id: int, now: dt.datetime, meta: Optional[dict] = None,
            replayed: bool = False) -> dict:
    """寄送端點的回應（設計 2.11「摘」）。meta＝本次組信的 {item_key: job}；回放時沒有，欄位由資料列推。"""
    run, items = _run_row(db, run_id), _run_items(db, run_id)
    rec = run_summary(db, run, now, items)
    details = []
    for r in items:
        dept, kind, label = _split_key(r.item_key)
        job = (meta or {}).get(r.item_key)
        to, cc = r.to or "", r.cc or ""
        if job is not None and not run.test_mode:   # 資料列有長度上限，畫面給完整清單
            to = ", ".join(job.get("to") or [])
            cc = "" if r.status == "skip" else ", ".join(job.get("cc") or [])
        job = job or {}
        details.append({"no": job.get("no"), "item_key": r.item_key, "department": dept, "kind": kind, "label": label,
                        "to": to, "cc": cc, "status": r.status, "count": r.count, "error": r.error or "",
                        "escalate_count": job.get("escalate_count", 0),
                        "escalate_missing": job.get("escalate_missing", "")})
    out = {k: rec[k] for k in ("run_id", "run_status", "incomplete", "is_stale", "can_new_request", "sent", "failed",
                               "partial", "skipped", "pending", "uncertain", "in_flight", "error")}
    out.update(total=len(items), details=details, by_dept=_by_dept(items), record=rec, replayed=replayed,
               record_pending=False, last_run_id=last_auto_run_id(db))
    return out


def state_view(db: Session, now: dt.datetime) -> dict:
    """畫面用的執行紀錄：last_run／history 由 mail_run＋mail_log 即時聚合，併上沒有對應輪的舊紀錄（設計 2.9）。"""
    st = get_state(db)
    runs = db.execute(select(MailRun.__table__).where(
        (MailRun.kind == "auto") | ((MailRun.kind == "test") & (MailRun.trigger == "test_run")))
        .order_by(MailRun.id.desc()).limit(30)).all()
    live = [run_summary(db, r, now) for r in runs]
    refs = [r.get("run_id") for r in st["history"] + [st["last_run"] or {}] if isinstance(r, dict) and r.get("run_id")]
    known = set(db.execute(select(MailRun.id).where(MailRun.id.in_(refs))).scalars()) if refs else set()

    def _old(rec) -> bool:
        return isinstance(rec, dict) and rec.get("run_id") not in known

    def _order(rec):
        return (rec.get("at") or "", rec.get("run_id") or 0)

    last = [r for r in live if r["kind"] == "auto"][:1] + ([st["last_run"]] if _old(st["last_run"]) else [])
    st["last_run"] = max(last, key=_order) if last else None
    st["history"] = sorted(live + [r for r in st["history"] if _old(r)], key=_order, reverse=True)[:30]
    return st


def _week_runs(db: Session, week: str):
    """該週最新一輪自動寄信（沒有回 None）。"""
    return db.execute(select(MailRun.__table__).where(MailRun.kind == "auto", MailRun.week == week)
                      .order_by(MailRun.id.desc()).limit(1)).one_or_none()


def _claim_heartbeat(db: Session, week: str, raw: str) -> Optional[dt.datetime]:
    """running 認領最後有動靜的時間：有對應輪看心跳；舊版認領看認領時間（沒帶時間＝None）。"""
    beat = db.execute(select(MailRun.heartbeat_at).where(
        MailRun.kind == "auto", MailRun.week == week, MailRun.claim_raw == raw)
        .order_by(MailRun.id.desc()).limit(1)).scalar()
    return beat or _claim_parts(raw)[1]


def this_week_stale(db: Session, now: dt.datetime) -> bool:
    week = iso_week(now.date())
    raw = _claim_raw(db, week)
    return _claim_parts(raw)[0] == "running" and _is_stale(_claim_heartbeat(db, week, raw), now)


# ── 寄送失敗告警（V2.109；GPT 檢核 #1～#4 改版）──
# 「告警事件」與「寄送嘗試」分開記：
#   事件＝AppSetting key "auto_mail_alert:<週>|<事件>"（key unique → 同一件事只會建一次，跨執行緒／多程序都成立）
#   寄送＝每次嘗試寫 MailLog（mode=alert）＋畫面顯示用的 auto_mail_state.alerts（最近 30 次，只給人看、不拿來去重）
# 寄不出（SMTP 壞、沒設告警收件人）→ 之後每次排程 tick 每 10 分鐘重試，直到寄出為止（14 天內的事件）。
# SMTP 本身壞掉時告警信也寄不出 → 由畫面紅色橫幅（alert_banner，唯讀）與 /api/health 補位。
ALERT_LABEL = "自動寄信告警"
ALERT_PREFIX = "auto_mail_alert:"
ALERT_RETRY_DAYS = 14
LAST_SENT_KEY = "auto_mail_last_sent"   # 最近一次「正式」寄送完成（不含測試模式／測試寄送）
_ALERT_FINAL = ("ok", "partial")          # partial＝部分收件人被拒：不重寄（避免已收到的人收兩次），橫幅提示


class _NoMail(Exception):
    pass


def _alert_key(week: str, key: str) -> str:
    return (ALERT_PREFIX + week + "|" + key)[:100]


def _dumps(v) -> str:
    return json.dumps(v, ensure_ascii=False, sort_keys=True)


def _load_alert(db: Session, akey: str) -> tuple:
    row = db.execute(select(AppSetting).where(AppSetting.key == akey)).scalars().first()
    if row is None:
        return None, None
    try:
        ev = json.loads(row.value or "{}")
    except ValueError:
        ev = {}
    return row.value, (ev if isinstance(ev, dict) else {})


def _cas_alert(db: Session, akey: str, old_raw: str, ev: dict) -> bool:
    r = db.execute(update(AppSetting).where(AppSetting.key == akey, AppSetting.value == old_raw)
                   .values(value=_dumps(ev)))
    db.commit()
    return (r.rowcount or 0) == 1


def raise_alert(db: Session, cfg: dict, week: str, key: str, subject: str, body: str,
                now: dt.datetime, fallback_super: bool = False) -> Optional[dict]:
    """建立告警事件（同 week＋key 在 DB 只會有一筆）並立刻試寄一次。已存在 → 不重建、回 None。不丟例外。"""
    akey = _alert_key(week, key)
    ev = {"week": week, "key": key, "subject": subject, "body": body,
          "created": now.isoformat(timespec="seconds"), "status": "pending", "attempts": 0,
          "last_try": None, "error": "", "to": "", "test_mode": False}
    if fallback_super:   # 沒設「告警收件人」時改寄最高管理員帳號的信箱（P15-A 備份卡住）
        ev["fallback_super"] = True
    try:
        db.add(AppSetting(key=akey, value=_dumps(ev)))
        db.commit()
    except IntegrityError:
        db.rollback()
        return None
    except Exception as e:  # noqa: BLE001
        db.rollback()
        log.error("auto mail alert create failed：%s", safe_error(e))
        return None
    return deliver_alert(db, cfg, akey, now)


def deliver_alert(db: Session, cfg: dict, akey: str, now: dt.datetime) -> Optional[dict]:
    """試寄一個告警事件。先 compare-and-set 成「寄送中」→ 兩個程序不會同時寄同一封。
    測試模式開著 → 只寄測試信箱（告警收件人寫在信件開頭）。回更新後的事件；沒寄（別人在寄／已寄過）回 None。"""
    try:
        raw, ev = _load_alert(db, akey)
        if ev is None or ev.get("status") in _ALERT_FINAL:
            return None
        if ev.get("status") == "sending":
            try:
                if ev.get("last_try") and now - dt.datetime.fromisoformat(ev["last_try"]) <= STALE_RUNNING:
                    return None
            except ValueError:
                pass
        real = list(cfg.get("alert_recipients") or [])
        if not real and ev.get("fallback_super"):
            real = _super_admin_emails(db)
        test = bool(cfg.get("test_mode"))
        to = list(cfg.get("test_addresses") or []) if test else real
        claim = dict(ev, status="sending", last_try=now.isoformat(timespec="seconds"),
                     attempts=int(ev.get("attempts") or 0) + 1, test_mode=test)
        if not _cas_alert(db, akey, raw, claim):
            return None
        raw = _dumps(claim)
        email_cfg = appsettings.get_email_config(db)
        err, status = "", "failed"
        if not real and ev.get("fallback_super"):
            err, status = "告警沒有可寄的管理員", "no_recipient"
            if ev.get("status") != "no_recipient":   # 只在變成沒人可寄時記一次
                log.warning("告警沒有可寄的管理員（名錄停用或沒有信箱），未寄出：%s", ev.get("key"))
        elif not real:
            err, status = "未設定告警收件人", "no_recipient"
        elif not to:
            err = "測試模式沒有測試收件信箱，告警未寄出"
        elif not test and not email_cfg.get("enabled"):
            err = "Email 設定未啟用寄信，告警未寄出"
        elif not (email_cfg.get("smtp_host") or "").strip() or not (email_cfg.get("from_default") or "").strip():
            err = "尚未設定 SMTP 主機或系統預設寄件人，告警未寄出"
        else:
            subj = ("[測試]" if test else "") + (email_cfg.get("subject_prefix") or "") + (ev.get("subject") or "")
            body = ev.get("body") or ""
            if test:
                body = ("[測試] 正式寄送時：告警收件人 %s\n（測試模式：只寄到測試信箱）\n%s\n\n" % (
                    "、".join(real), "─" * 30)) + body
            from_addr = email_cfg["from_default"].strip()
            try:
                srv = smtplib.SMTP(email_cfg["smtp_host"].strip(), int(email_cfg.get("smtp_port") or 25), timeout=20)
                try:
                    if email_cfg.get("use_tls"):
                        srv.starttls()
                    refused = srv.sendmail(from_addr, to, mailer._build_message(from_addr, ", ".join(to), [], subj,
                                                                                body).as_string())
                finally:
                    try:
                        srv.quit()
                    except Exception:  # noqa: BLE001
                        pass
                status, err = ("partial", refused_text(refused)) if refused else ("ok", "")
            except Exception as e:  # noqa: BLE001
                err = "告警信寄不出：%s" % str(e)[:200]
        done = dict(claim, status=status, error=err, to=", ".join(to) if real else "")
        db.execute(update(AppSetting).where(AppSetting.key == akey).values(value=_dumps(done)))
        db.commit()
        if status != "no_recipient" or int(claim["attempts"]) == 1:   # 沒收件人只記第一次，避免每 10 分鐘洗紀錄
            try:
                if status == "no_recipient":
                    raise _NoMail   # 沒有收件人＝沒有寄信動作，不進逐封發信紀錄（事件與畫面紀錄照記）
                db.add(MailLog(sender=SCHED_USER + ("[測試模式]" if test else ""),
                               owner=("%s｜%s" % (ALERT_LABEL, ev.get("key") or ""))[:100], to=done["to"][:300], cc="",
                               mode="test" if test else "alert", status=status, count=0, error=err or None))
                db.commit()
            except _NoMail:
                pass
            except Exception:  # noqa: BLE001
                db.rollback()
            _push_state(db, alert={k: done.get(k) for k in ("week", "key", "subject", "to", "status", "error",
                                                              "test_mode", "attempts")} | {"at": done["last_try"]})
        return done
    except Exception as e:  # noqa: BLE001
        db.rollback()
        log.error("auto mail alert deliver failed：%s", safe_error(e))
        return None


def _super_admin_emails(db: Session) -> list[str]:
    """沒設告警收件人時的回退名單：啟用中的最高管理員信箱；名錄停用、會被擋登入的不寄（同 W23 登入判斷）。"""
    rows = db.execute(select(User).where(User.is_active.is_(True))).scalars().all()
    return sorted({(u.email or "").strip() for u in rows
                   if config.canon_role(u.role) == config.ROLE_SUPER and (u.email or "").strip()
                   and not roles.directory_blocked(db, u)})


def list_alerts(db: Session) -> list[tuple]:
    rows = db.execute(select(AppSetting).where(AppSetting.key.like(ALERT_PREFIX + "%"))).scalars().all()
    out = []
    for r in rows:
        try:
            ev = json.loads(r.value or "{}")
        except ValueError:
            continue
        if isinstance(ev, dict):
            out.append((r.key, ev))
    out.sort(key=lambda x: x[1].get("created") or "", reverse=True)
    return out


def retry_alerts(db: Session, cfg: dict, now: dt.datetime) -> int:
    """排程每次 tick 呼叫：沒寄出的告警（寄不出／沒收件人）每 10 分鐘重試，直到寄出（只看 14 天內的事件）。"""
    n = 0
    for akey, ev in list_alerts(db):
        if ev.get("status") in _ALERT_FINAL:
            continue
        try:
            if now - dt.datetime.fromisoformat(ev.get("created") or "") > dt.timedelta(days=ALERT_RETRY_DAYS):
                continue
            if ev.get("last_try") and now - dt.datetime.fromisoformat(ev["last_try"]) < RETRY_EVERY:
                continue
        except ValueError:
            continue
        if (ev.get("status") == "no_recipient" and not cfg.get("alert_recipients")
                and not (ev.get("fallback_super") and _super_admin_emails(db))):
            continue
        if deliver_alert(db, cfg, akey, now) is not None:
            n += 1
    return n


ALERT_BACKFILL_GRACE = dt.timedelta(minutes=1)   # 剛收尾的輪先留給寄它的那條執行緒發（它才知道「主管沒收到」）


def _alert_for_run(db: Session, cfg: dict, week: str, now: dt.datetime, run_id: int,
                   details: Optional[list] = None) -> None:
    """一輪寄完（不是「整批寄不出、等重試」）若中途停手／有沒寄到／部分被拒／略過／整批錯誤／應升級但沒主管 → 告警。
    鍵固定 run:<run_id>，同一輪只建一次。details 給不出來（事後補建）時，不列「主管沒收到」。"""
    run, items = _run_row(db, run_id), _run_items(db, run_id)
    if run is None:
        return
    bad = [r for r in items if r.status not in ("ok", "confirmed")]
    esc_miss = [d for d in (details or []) if d.get("escalate_missing")]
    stopped = run.status in ("aborted", "interrupted")
    if not (stopped or bad or run.error_kind or esc_miss):
        return
    n = _tally([r.status for r in items], _active(run, now))
    sent, unsent = n["sent"] + n["partial"], n["pending"] + n["failed"]
    at = run.created_at.isoformat(timespec="seconds")
    lines = ["每週自動寄信（%s，%s）需要處理：" % (week, at[:16].replace("T", " ")),
             "已寄出 %d 封、未寄 %d 封、不確定 %d 封%s（共 %d），另略過 %d 封" % (
                 sent, unsent, n["uncertain"], "、寄送中 %d 封" % n["in_flight"] if n["in_flight"] else "",
                 sent + unsent + n["uncertain"] + n["in_flight"], n["skipped"])]
    if stopped and not sent and not n["uncertain"]:
        lines.append("這一輪沒有寄出任何信。")
    elif stopped:
        lines.append("寄送中途停止，系統不會自動重寄；請先到寄送紀錄確認，不要直接重寄。")
    error = next((r.error or "" for r in items if r.status == "failed"), "") if run.error_kind else ""
    if error:
        lines.append("整批錯誤：%s" % error)
    if bad:
        lines += ["", "一、沒寄到（或部分收件人被拒）的信："]
        st_txt = {"skip": "略過", "partial": "部分被拒", "failed": "失敗", "pending": "未寄"}
        for i, r in enumerate(bad, 1):
            dept, kind, label = _split_key(r.item_key)
            job = next((d for d in (details or []) if d.get("item_key") == r.item_key), {})
            lines.append("%d. %s｜%s｜%s｜收件人 %s｜%s｜%s%s" % (
                i, dept, KIND_LABEL.get(kind, kind), label, r.to or "（無）",
                "寄送中" if r.status == "sending" and _active(run, now) else st_txt.get(r.status, "不確定"),
                r.error or "",
                "｜含升級項目 %d 筆" % job["escalate_count"] if job.get("escalate_count") else ""))
    if esc_miss:
        lines += ["", "%s、應升級但主管沒收到（請到設定補「升級副本（主管）」）：" % ("二" if bad else "一")]
        for i, d in enumerate(esc_miss, 1):
            lines.append("%d. %s｜%s｜升級項目 %d 筆｜%s" % (i, d.get("department") or "", d.get("label") or "",
                                                       d.get("escalate_count") or 0, d.get("escalate_missing")))
    lines += ["", "請到系統「自動寄信排程 → 紀錄」與「逐封發信紀錄」查看；查無信箱的請補帳號信箱或部門窗口。",
              "（本信由弱點彙總系統自動發送）"]
    if stopped and (n["uncertain"] or unsent):
        subject = "【告警】弱點自動寄信 %s 寄送未完成（已寄 %d、未寄 %d、不確定 %d）" % (week, sent, unsent, n["uncertain"])
    else:
        subject = "【告警】弱點自動寄信 %s 有 %d 封沒寄到、%d 封應升級未送主管" % (week, len(bad), len(esc_miss))
    raise_alert(db, cfg, week, "run:%d" % run.id, subject, "\n".join(lines), now)


def _backfill_alerts(db: Session, cfg: dict, now: dt.datetime) -> None:
    """告警由資料推得：寄完來不及發（重啟、遇忙、被對帳）的輪在這裡補建（設計 2.4）。"""
    runs = db.execute(select(MailRun.__table__).where(
        MailRun.kind == "auto", MailRun.status != "sending",
        MailRun.created_at >= now - dt.timedelta(days=ALERT_RETRY_DAYS)).order_by(MailRun.id)).all()
    for run in runs:
        if (run.owner_token and run.finished_at
                and dt.timedelta(0) <= now - run.finished_at < ALERT_BACKFILL_GRACE):
            continue
        akey = _alert_key(run.week, "run:%d" % run.id)
        if db.execute(select(AppSetting.key).where(AppSetting.key == akey)).first() is not None:
            continue
        last = db.execute(select(MailRun.error_kind, MailRun.test_mode)
                          .where(MailRun.root_run_id == run.root_run_id).order_by(MailRun.id.desc()).limit(1)).one()
        if mailrun.claim_result(_chain_states(db, run.root_run_id), last.error_kind, last.test_mode) == "retry":
            continue   # 等重試中：到截止仍失敗由漏寄告警處理
        _alert_for_run(db, cfg, run.week, now, run.id)


def _reconcile(db: Session, cfg: dict, now: dt.datetime) -> dict:
    """對帳（解開停滯的輪與認領）並發出該發的告警。漏寄清單與操作紀錄由 mailrun.reconcile 寫好了。"""
    out = mailrun.reconcile(db, now)

    def _alerts():
        if out["legacy"]:
            week = iso_week(now.date())
            raise_alert(db, cfg, week, "interrupted", "【告警】弱點自動寄信 %s 寄送中斷（寄出狀況不確定）" % week,
                        "每週自動寄信寄送中斷（程序中途停止），寄出狀況不確定，系統不會自動重寄。\n"
                        "請先到寄送紀錄確認，不要直接重寄。\n（本信由弱點彙總系統自動發送）", now)
        _backfill_alerts(db, cfg, now)

    _quietly(db, "alert after reconcile", _alerts)
    return out


def _record_missed(db: Session, cfg: dict, week: str, now: dt.datetime, reason: str, action: str,
                   sched: Optional[dt.datetime] = None) -> None:
    sched = sched or _sched_dt(cfg, now)
    m = {"week": week, "scheduled": sched.isoformat(timespec="minutes"),
         "detected_at": now.isoformat(timespec="seconds"), "reason": reason}
    _push_state(db, missed=m)
    security.log_audit(db, username=SCHED_USER, action=action, target="week:" + week,
                       detail="排程 %s：%s" % (m["scheduled"], reason))
    raise_alert(db, cfg, week, action.replace("auto_mail_", ""), "【告警】弱點自動寄信 %s 沒有完成" % week,
                "每週自動寄信（排程 %s）沒有完成：\n%s\n\n請到系統「自動寄信排程」確認後手動「立即寄出一次」。\n"
                "（本信由弱點彙總系統自動發送）" % (m["scheduled"].replace("T", " "), reason), now)


# 本週算「完成」只有正式寄出（sent）；測試模式寄出（test）不算——正式收件人沒收到（GPT 檢核 #4）
_DONE = ("sent",)
_ALERT_STATUS = {None: "排程沒有執行（服務可能沒開，或排程執行緒停了）", "missed": "已過補寄截止，沒有寄出",
                 "error": "寄送出錯（寄出狀況請看寄送紀錄）", "interrupted": "寄送中斷（可能只寄出一部分）",
                 "retry": "整批寄不出（SMTP／設定問題）", "running": "寄送中卡住（寄出狀況請看寄送紀錄）",
                 "test": "本週是測試模式寄送（正式收件人沒有收到）"}


def week_unsent(db: Session, cfg: dict, now: dt.datetime, back: int = 0) -> Optional[dict]:
    """第 back 週前（0＝本週）的排程：已過補寄截止、正式寄送沒完成 → 回 {week, sched, status}；否則 None。
    未啟用、該週暫停、排程時間之後才開啟、寄送中（未逾時）都不算。橫幅、/api/health、tick 共用。"""
    if not cfg.get("enabled"):
        return None
    sched = _sched_dt(cfg, now - dt.timedelta(days=7 * back))
    week = iso_week(sched.date())
    if (cfg.get("paused_week") or "") == week or now <= _window_end(cfg, sched):
        return None
    ea = cfg.get("enabled_at")
    try:
        if ea and dt.datetime.fromisoformat(ea) >= sched:   # 排程時間（含）之後才開啟 → 不算
            return None
    except ValueError:
        pass
    raw = _claim_raw(db, week)
    st = _claim_parts(raw)[0]
    if st in _DONE:
        return None
    if st == "running":
        beat = _claim_heartbeat(db, week, raw)
        if beat and now - beat <= STALE_RUNNING:
            return None
    return {"week": week, "sched": sched, "status": st}


def _unsent_detail(db: Session, week: str, status: Optional[str], now: dt.datetime) -> str:
    """紅旗附的筆數；舊版留下、沒有輪次紀錄的中斷只能說不確定。"""
    if status not in ("running", "interrupted", "error"):
        return ""
    run = _week_runs(db, week)
    if run is None:
        return "，寄出狀況不確定" if status != "error" else ""
    n = _tally([r.status for r in _run_items(db, run.id)], _active(run, now))
    return "（已寄出 %d、未寄 %d、不確定 %d%s）" % (
        n["sent"] + n["partial"], n["pending"] + n["failed"], n["uncertain"],
        "、寄送中 %d" % n["in_flight"] if n["in_flight"] else "")


def alert_banner(db: Session, now: Optional[dt.datetime] = None) -> list[dict]:
    """給 Super Admin 畫面的紅色橫幅（唯讀，不寄信；GPT 檢核 #1）：
    1) 本週（與上週從未處理過的）排程已過補寄截止，正式寄送仍沒完成；
    2) 本週／上週有告警事件還沒寄出（沒設告警收件人／SMTP 寄不出／部分被拒）。"""
    now = now or dt.datetime.now()
    from . import backupalert
    out: list[dict] = backupalert.banner(db, now)
    try:
        cfg = get_settings(db)
        for back in (0, 1):
            u = week_unsent(db, cfg, now, back)
            if u and (back == 0 or u["status"] is None):   # 上週只看「完全沒處理過」的
                todo = ("請先到寄送紀錄確認，不要直接重寄。" if u["status"] in ("running", "interrupted", "error")
                        else "請打開「自動寄信排程」確認並手動寄出。")
                out.append({"level": "error", "week": u["week"],
                            "text": "%s 自動寄信沒有完成（排程 %s）：%s%s。%s" % (
                                u["week"], u["sched"].strftime("%m/%d %H:%M"),
                                _ALERT_STATUS.get(u["status"], u["status"]),
                                _unsent_detail(db, u["week"], u["status"], now), todo)})
        weeks = {iso_week(now.date()), iso_week((now - dt.timedelta(days=7)).date())}
        for _k, ev in list_alerts(db):
            if ev.get("week") in weeks and ev.get("status") not in ("ok",):
                out.append({"level": "error", "week": ev.get("week"),
                            "text": "告警信沒寄出（%s）：%s。請打開「自動寄信排程 → 紀錄」查看。" % (
                                ev.get("error") or ev.get("status"), ev.get("subject") or "")})
                break
    except Exception as e:  # noqa: BLE001 - 橫幅失敗不擋畫面
        db.rollback()
        log.error("auto mail banner failed：%s", safe_error(e))
    return out


def health_status(db: Session, now: Optional[dt.datetime] = None) -> dict:
    """給外部監控（WhatsUp 等）輪詢的自動寄信狀態：不含任何姓名／信箱，只有狀態欄位。"""
    now = now or dt.datetime.now()
    cfg = get_settings(db)
    week = iso_week(now.date())
    last = appsettings.get_json(db, LAST_SENT_KEY, None)
    pending = sum(1 for _k, ev in list_alerts(db) if ev.get("status") not in ("ok",)
                  and ev.get("week") in (week, iso_week((now - dt.timedelta(days=7)).date())))
    return {"enabled": bool(cfg.get("enabled")), "test_mode": bool(cfg.get("test_mode")),
            "week": week, "week_state": claim_status(db, week) or "none",
            "last_formal_sent_at": last if isinstance(last, str) else None,
            "overdue_unsent": week_unsent(db, cfg, now, 0) is not None,
            "alerts_undelivered": pending}


def _after_run(db: Session, cfg: dict, week: str, now: dt.datetime, run_id: int, meta: dict) -> dict:
    """寄完（收尾已提交）之後：組回應，再各自寫執行紀錄與告警。"""
    res = _result(db, run_id, now, meta)
    _quietly(db, "push state", lambda: _push_state(db, run=res["record"]))
    if _quietly(db, "read claim", lambda: claim_status(db, week)) != "retry":
        _quietly(db, "run alert", lambda: _alert_for_run(db, cfg, week, now, run_id, res["details"]))
    return res


def _audit_run(db: Session, week: str, test: bool, r: dict) -> None:
    _quietly(db, "audit", lambda: security.log_audit(
        db, username=SCHED_USER, action="auto_mail_run", target="week:" + week,
        detail="%ssent=%d failed=%d skipped=%d %s%s" % (
            "[測試模式] " if test else "", r["sent"], r["failed"], r["skipped"],
            "partial=%d " % r["partial"] if r.get("partial") else "", r.get("error") or "")))


def _build_failed(db: Session, cfg: dict, now: dt.datetime, week: str, reason: str, test: bool,
                  old_raw: Optional[str], error: Exception) -> dict:
    """開輪前組信就出錯（確定 0 封）：認領標 error，本週不自動重試，記紀錄、告警、操作紀錄。"""
    db.rollback()
    msg = safe_error(error)[:300]   # 寫進 log／紀錄／告警信的例外摘要：不含 SQL 參數
    log.error("auto mail run failed：%s", msg)
    claimed = (try_claim(db, week, "error") if old_raw is None
               else _cas_claim(db, week, old_raw, "error"))
    if not claimed:
        return {"action": "idle", "reason": "其他程序已認領本週"}
    rec = {"week": week, "at": now.isoformat(timespec="seconds"), "trigger": "schedule", "by": SCHED_USER,
           "test_mode": test, "sent": 0, "failed": 0, "skipped": 0, "error": msg, "summary": []}
    _quietly(db, "push state", lambda: _push_state(db, run=rec))
    _quietly(db, "error alert", lambda: raise_alert(
        db, cfg, week, "error", "【告警】弱點自動寄信 %s 執行出錯，本週沒有寄出" % week,
        "每週自動寄信執行時出錯，本週沒有寄出任何信（本週標為錯誤，不會自動重寄）：\n%s\n\n"
        "請到系統「自動寄信排程」確認後手動「立即寄出一次」。\n（本信由弱點彙總系統自動發送）" % msg, now))
    _audit_run(db, week, test, rec)
    return {"action": "send", "reason": reason, "result": {"error": msg, "record": rec}}


def _send_round(db: Session, cfg: dict, now: dt.datetime, week: str, reason: str,
                old_raw: Optional[str] = None) -> dict:
    """排程寄一輪：組信（只讀）→ 開輪（認領同一交易）→ 逐封 → 收尾。old_raw＝重試時要接手的認領值。"""
    redirect = cfg["test_addresses"] if cfg.get("test_mode") else None
    test = redirect is not None
    try:
        email_cfg = appsettings.get_email_config(db)
        jobs = build_jobs(db, cfg, email_cfg, now.date())
        items, mails, config_error, meta = _prepare(email_cfg, jobs, redirect)
    except Exception as e:  # noqa: BLE001 - 不讓排程掛掉
        if isinstance(e, OperationalError) and is_busy(e):
            raise   # 什麼都沒寫，下一分鐘照常重跑
        return _build_failed(db, cfg, now, week, reason, test, old_raw, e)
    db.rollback()
    try:
        opened = mailrun.open_run(
            db, kind="auto", week=week, items=items, request_id=uuid.uuid4().hex, trigger="schedule",
            by_user=SCHED_USER, sender=SCHED_USER + ("[測試模式]" if test else ""), test_mode=test, now=now,
            may_claim=(lambda raw: raw == old_raw) if old_raw else None)
    except mailrun.LockHeld:
        return {"action": "idle", "reason": "另一輪寄送進行中"}
    except mailrun.OpenRefused:
        return {"action": "idle", "reason": "其他程序已認領本週"}
    try:
        _send(db, opened, mails, email_cfg, config_error, now, SendHooks())
    except OperationalError:
        raise   # 收尾寫不進去：由之後的對帳收斂
    except Exception as e:  # noqa: BLE001 - 已盡力收尾；排程不掛掉
        db.rollback()
        log.error("auto mail run failed：%s", safe_error(e))
    res = _after_run(db, cfg, week, now, opened.run_id, meta)
    _audit_run(db, week, test, res)
    return {"action": "send", "reason": reason, "result": res}


def _check_last_week(db: Session, cfg: dict, now: dt.datetime) -> None:
    """上週排程完全沒處理過（服務整週沒開到補寄截止之後）→ 本週第一次 tick 補記漏寄＋告警。
    認領列 key unique → 多個程序只有一個記得進去。"""
    u = week_unsent(db, cfg, now, 1)
    if u and u["status"] is None and try_claim(db, u["week"], "missed", now):
        _record_missed(db, cfg, u["week"], now, "服務在排程時間到補寄截止都沒有執行，這週沒有寄出（本週才發現）",
                       "auto_mail_missed", sched=u["sched"])


def _rules_stale(db: Session) -> Optional[str]:
    """最新一批的判斷規則版本跟伺服器不同（升版後還沒重算）→ 回說明字串；一致或無資料 → None。
    裁判 2026-11-23：沒重算就寄，信裡是舊規則算的期限（違反不掉球、數字要準）。重算＝最高管理員開一次網頁。"""
    try:
        from . import logic as _lg
        from .query import latest_batch as _lb
        b = _lb(db)
        if b is None:
            return None
        rv = getattr(b, "rules_version", None)
        if rv != _lg.RULES_VERSION:
            return "最新一批資料的判斷規則版本（%s）跟系統（%s）不同，尚未重算" % (rv or "未記錄", _lg.RULES_VERSION)
    except Exception as e:  # noqa: BLE001
        log.error("rules version check failed：%s", safe_error(e))
    return None


def tick(db: Session, now: Optional[dt.datetime] = None) -> dict:
    """排程每分鐘呼叫一次。回 {action, reason, result?}。"""
    now = now or dt.datetime.now()
    with _full_scope():
        cfg = get_settings(db)
        try:   # 告警補寄、上週漏寄偵測：失敗不影響本週寄送
            from . import backupalert
            backupalert.flush(db)   # 當時資料庫寫不進去的備份卡住告警，這裡補寫、補寄
            retry_alerts(db, cfg, now)
            _check_last_week(db, cfg, now)
        except Exception as e:  # noqa: BLE001
            db.rollback()
            log.error("auto mail alert housekeeping failed：%s", safe_error(e))
        # 寄送中卡太久＝程序中途死掉：對帳解開、記一筆，不自動重寄（可能已寄出一部分）
        out = _quietly(db, "reconcile", lambda: _reconcile(db, cfg, now))
        if out and out["week_interrupted"]:
            return {"action": "interrupted", "reason": "寄送中斷"}
        week = iso_week(now.date())
        raw = _claim_raw(db, week)
        st, at = _claim_parts(raw)
        # 整批寄不出（SMTP 連不上等）：補寄截止前每 10 分鐘重試；過了截止記一次「錯誤未寄出」
        if st == "retry" and cfg.get("enabled") and (cfg.get("paused_week") or "") != week:
            if now <= _window_end(cfg, _sched_dt(cfg, now)):
                if at and now - at < RETRY_EVERY:
                    return {"action": "idle", "reason": "等待重試"}
                return _send_round(db, cfg, now, week, "重試（上次整批寄不出）", old_raw=raw)
            if _cas_claim(db, week, raw, "error"):
                _record_missed(db, cfg, week, now, "到補寄截止仍寄不出（SMTP／設定錯誤），本週未寄出", "auto_mail_missed")
                return {"action": "missed", "reason": "重試到截止仍失敗"}
            return {"action": "idle", "reason": "狀態已變更"}
        action, reason = decide(cfg, now, st)
        if action == "send":
            stale = _rules_stale(db)
            if stale:   # 先不寄、告警請管理者開頁重算；重算完下一分鐘就會照常寄（補寄截止前）
                raise_alert(db, cfg, week, "rules_stale", "自動寄信暫停：資料尚未用新判斷規則重算",
                            stale + "。" + chr(10) + "請用最高管理員帳號開啟弱點系統首頁一次（會自動重算），重算完成後排程會在補寄截止前自動寄出。",
                            now)
                return {"action": "idle", "reason": "等待規則重算：" + stale}
            return _send_round(db, cfg, now, week, reason)
        if action == "missed":
            if try_claim(db, week, "missed", now):
                _record_missed(db, cfg, week, now, reason, "auto_mail_missed")
                return {"action": "missed", "reason": reason}
            return {"action": "idle", "reason": "漏寄已記錄"}
        return {"action": action, "reason": reason}


_ANY = object()   # run_now 沒給 expected_last_run_id（程式內部呼叫）


class RunRefused(ValueError):
    """立即寄出被擋（端點轉 409）。body＝設計 2.5 的回應本體。"""

    def __init__(self, code: str, detail: str, can_force: bool = False, run_id: Optional[int] = None,
                 last_run_id: Optional[int] = None, counts: Optional[dict] = None):
        super().__init__(detail)
        self.body = {"detail": detail, "code": code, "can_force": can_force, "run_id": run_id,
                     "last_run_id": last_run_id,
                     "counts": counts or {"sent": 0, "pending": 0, "uncertain": 0, "failed": 0, "in_flight": 0}}


def _counts(db: Session, run, now: dt.datetime) -> dict:
    """409 用的筆數。sent 含部分被拒（那些信已寄出）。"""
    n = _tally([r.status for r in _run_items(db, run.id)], _active(run, now))
    return {"sent": n["sent"] + n["partial"], "pending": n["pending"], "uncertain": n["uncertain"],
            "failed": n["failed"], "in_flight": n["in_flight"]}


def _counts_text(c: dict) -> str:
    return "已寄 %d／未寄 %d／不確定 %d" % (c["sent"], c["pending"] + c["failed"], c["uncertain"]) + (
        "／寄送中 %d" % c["in_flight"] if c.get("in_flight") else "")


def _in_progress(db: Session, run_id: Optional[int], now: dt.datetime) -> RunRefused:
    run = _run_row(db, run_id) if run_id else None
    c = _counts(db, run, now) if run is not None else None
    return RunRefused("in_progress", "寄送正在進行中，請稍後再看寄送紀錄" + ("（%s）" % _counts_text(c) if c else ""),
                      run_id=run.id if run is not None else None, last_run_id=last_auto_run_id(db), counts=c)


def can_force(db: Session, cfg: dict, week: str) -> tuple:
    """回 (可否整批強制重寄, 提示文字)。只看本週的鏈（設計 2.5）。"""
    run = _week_runs(db, week)
    if run is None:
        warn = "舊版留下的中斷，寄出狀況不確定" if claim_status(db, week) == "interrupted" else ""
        return True, warn
    states = list(mailrun.best_states(_chain_states(db, run.root_run_id)).values())
    open_left = "pending" in states or "uncertain" in states
    if not (open_left and states.count("sent") + states.count("uncertain") > 0):
        return True, ""
    if run.test_mode and not cfg.get("test_mode"):
        return True, "本週先前只有測試模式寄送中斷，可強制正式寄出"
    return False, ""


def _already_claimed(db: Session, cfg: dict, week: str, status: Optional[str], now: dt.datetime) -> RunRefused:
    ok, note = can_force(db, cfg, week)
    run = _week_runs(db, week)
    c = _counts(db, run, now) if run is not None else None
    if ok:
        detail = "本週已處理過（%s），若確定要再寄一次請勾「強制」%s" % (status, "（%s）" % note if note else "")
    else:
        detail = "本週%s寄出一部分（%s），不可整批重寄；請到寄送紀錄做補寄或人工確認" % (
            "已" if c["sent"] else "可能已", _counts_text(c))
    return RunRefused("already_claimed", detail, can_force=ok, run_id=run.id if run is not None else None,
                      last_run_id=last_auto_run_id(db), counts=c)


def _replay(db: Session, cfg: dict, request_id: str, who: str, now: dt.datetime) -> Optional[dict]:
    """同一個 request_id 再送：不寄，回那一輪的現況（設計 2.6）。沒送過回 None。"""
    def _find():
        return db.execute(select(MailRun.__table__).where(MailRun.request_id == request_id)).one_or_none()

    run = _find()
    if run is None:
        return None
    if run.status == "sending" and _is_stale(run.heartbeat_at, now):
        try:
            _reconcile(db, cfg, now)
        except OperationalError as e:   # 往外丟會變成「沒有寄出任何信件」，但那一輪可能已寄出一部分
            if not is_busy(e):
                raise
            db.rollback()               # 對帳寫不進去：下面只讀那一輪的現況回應
        run = _find()
    if (run.kind, run.trigger, run.by_user) != ("auto", "run_now", who[:100]):
        raise RunRefused("request_conflict", "這個請求識別碼已經用在另一次寄送，請重新整理網頁",
                         last_run_id=last_auto_run_id(db))
    if run.status == "sending":
        refused = _in_progress(db, run.id, now)
        refused.body["is_stale"] = _is_stale(run.heartbeat_at, now)
        raise refused
    return _result(db, run.id, now, replayed=True)


def run_now(db: Session, now: dt.datetime, who: str, force: bool = False, request_id: Optional[str] = None,
            expected_last_run_id=_ANY, hooks: Optional[SendHooks] = None) -> dict:
    """立即寄出一次（Super Admin 手動）。會認領本週，排程就不會再寄；本週已寄過要 force 才能再寄，
    本週已寄出一部分而沒寄完的不能整批重寄。漏寄、整批寄不出等待重試中 → 不用 force。
    被擋丟 RunRefused（端點轉 409）。測試模式開著時一樣只寄測試信箱。"""
    hooks = hooks or SendHooks()
    request_id = request_id or uuid.uuid4().hex
    who = who or ""
    cfg = get_settings(db)
    week = iso_week(now.date())
    done = _replay(db, cfg, request_id, who, now)
    if done is not None:
        return done
    stale = _rules_stale(db)
    if stale:
        raise RunRefused("rules_stale", stale + "；請重新整理首頁讓系統重算後再寄", last_run_id=last_auto_run_id(db))
    redirect = cfg["test_addresses"] if cfg.get("test_mode") else None
    with _full_scope():
        email_cfg = appsettings.get_email_config(db)
        jobs = build_jobs(db, cfg, email_cfg, now.date())
        items, mails, config_error, meta = _prepare(email_cfg, jobs, redirect)
    db.rollback()

    def _check(s: Session) -> None:
        if expected_last_run_id is not _ANY and expected_last_run_id != last_auto_run_id(s):
            raise RunRefused("stale_view", "畫面資料已過期（剛剛有另一次寄送），請重新整理後再試",
                             last_run_id=last_auto_run_id(s))

    def _may_claim(raw: str) -> bool:
        if _claim_parts(raw)[0] in ("missed", "retry"):
            return True
        return bool(force) and can_force(db, cfg, week)[0]

    for attempt in (1, 2):
        try:
            opened = mailrun.open_run(
                db, kind="auto", week=week, items=items, request_id=request_id, trigger="run_now", by_user=who,
                sender=(who or "(未登入)") + ("[測試模式]" if redirect is not None else ""),
                test_mode=redirect is not None, now=now, check=_check, may_claim=_may_claim)
            break
        except mailrun.DuplicateRequest:
            return _replay(db, cfg, request_id, who, now)
        except mailrun.LockHeld as e:
            if attempt == 1:
                _reconcile(db, cfg, now)
                continue
            raise _in_progress(db, e.run_id, now)
        except mailrun.ClaimTaken as e:
            status = _claim_parts(e.raw)[0]
            if status != "running":
                raise _already_claimed(db, cfg, week, status, now)
            if attempt == 1:
                _reconcile(db, cfg, now)
                continue
            run = _week_runs(db, week)
            raise _in_progress(db, run.id if run is not None else None, now)
    hooks.opened(opened.run_id)
    try:
        _send(db, opened, mails, email_cfg, config_error, now, hooks)
    except OperationalError:
        raise   # 遇忙：端點依旗標回 503
    except Exception:
        db.rollback()
        _quietly(db, "after run", lambda: _after_run(db, cfg, week, now, opened.run_id, meta))
        raise
    return _after_run(db, cfg, week, now, opened.run_id, meta)


def _run_test(db: Session, now: dt.datetime, who: str, email_cfg: dict, jobs: list, addresses: list, trigger: str,
              label: str, departments: Optional[list], include_skipped: bool, hooks: Optional[SendHooks]) -> dict:
    """測試寄送：開輪但不上鎖、不認領。"""
    hooks = hooks or SendHooks()
    items, mails, config_error, meta = _prepare(email_cfg, jobs, addresses, include_skipped)
    db.rollback()
    opened = mailrun.open_run(db, kind="test", week=iso_week(now.date()), items=items, request_id=uuid.uuid4().hex,
                              trigger=trigger, by_user=who or "", sender=(who or "(未登入)") + label,
                              test_mode=True, now=now, scope_params={"departments": departments})
    hooks.opened(opened.run_id)
    _send(db, opened, mails, email_cfg, config_error, now, hooks)
    return _result(db, opened.run_id, now, meta)


@_scoped
def test_run(db: Session, now: dt.datetime, who: str, addresses: list[str],
             departments: Optional[list] = None, hooks: Optional[SendHooks] = None) -> dict:
    """完整測試寄送：跟正式一模一樣組信，全部改寄 addresses。不認領本週、不改 last_run（只進歷史）。"""
    cfg = get_settings(db)
    email_cfg = appsettings.get_email_config(db)
    jobs = build_jobs(db, cfg, email_cfg, now.date(), departments=departments)
    res = _run_test(db, now, who, email_cfg, jobs, addresses, "test_run", "[完整測試]", departments, False, hooks)
    _quietly(db, "push state", lambda: _push_state(db, run=res["record"], set_last=False))
    return res


@_scoped
def sample_test(db: Session, now: dt.datetime, who: str, addresses: list[str], department: str,
                hooks: Optional[SendHooks] = None) -> dict:
    """單一範例：選一個部門，盤點週報＋第一封催辦信各一封，寄到 addresses（不論該部門有沒有勾選）。"""
    cfg = get_settings(db)
    email_cfg = appsettings.get_email_config(db)
    jobs = build_jobs(db, cfg, email_cfg, now.date(), departments=[department], force=True)
    inv = [j for j in jobs if j["kind"] == KIND_INV][:1]
    dun = [j for j in jobs if j["kind"] == KIND_DUN]
    dun = ([j for j in dun if j["mode"] != "skip"] or dun)[:1]
    s = _run_test(db, now, who, email_cfg, inv + dun, addresses, "test", "[範例測試]", [department], True, hooks)
    s["note"] = "" if dun else "此部門目前沒有 %s 天內到期的未結弱點，只寄盤點週報範例" % cfg.get("dunning_days")
    return s


@_scoped
def preview(db: Session, now: dt.datetime, departments: Optional[list] = None) -> dict:
    cfg = get_settings(db)
    email_cfg = appsettings.get_email_config(db)
    jobs = build_jobs(db, cfg, email_cfg, now.date(), departments=departments)
    send = [j for j in jobs if j["mode"] != "skip" and j["to"]]
    if cfg.get("test_mode"):   # 測試模式：預覽直接顯示「實際會寄到」的測試信箱（正式收件人另列；GPT 檢核 #10）
        send_ids = {id(j) for j in send}
        for j in jobs:
            j["actual_to"] = list(cfg.get("test_addresses") or []) if id(j) in send_ids else []
            j["actual_cc"] = []
            if "final_to" in j:   # 測試模式：最後 To＝測試信箱、CC 一律不寄
                j["final_to"], j["final_cc"] = list(j["actual_to"]), []
                j["final_to_reason"] = "測試模式改寄測試信箱（正式：%s）" % j.get("final_to_reason", "")
                j["final_cc_reason"] = "測試模式不寄 CC（正式：%s）" % j.get("final_cc_reason", "")
    return {
        "jobs": jobs,
        "totals": {"mails": len(send), "skipped": len(jobs) - len(send),
                   "inventory": sum(1 for j in send if j["kind"] == KIND_INV),
                   "dunning": sum(1 for j in send if j["kind"] == KIND_DUN),
                   "escalated": sum(1 for j in send if j.get("escalate_cc")),   # 會副本主管的催辦信封數
                   "escalate_missing": sum(1 for j in jobs if j.get("escalate_missing")),   # 應升級但沒人收
                   "escalate_pending": sum(1 for j in send if j.get("escalate_note") and j.get("escalate_would_cc"))},   # 開關打開才會副本主管
        "test_mode": bool(cfg.get("test_mode")), "test_addresses": cfg.get("test_addresses") or [],
        "alert_recipients": cfg.get("alert_recipients") or [],
    }


# ── 背景執行緒 ──
_THREAD: Optional[threading.Thread] = None
_LOCK = threading.Lock()


def thread_disabled() -> bool:
    """WEBVULN_AUTO_MAIL_THREAD=0 → 不啟動排程執行緒（測試、或要停用時）。"""
    return os.environ.get("WEBVULN_AUTO_MAIL_THREAD", "1").strip().lower() in ("0", "false", "no", "off")


def _loop(factory: Callable[[], Session], interval: int) -> None:
    time.sleep(min(30, interval))   # 開機先讓 init_db／快照暖機跑完
    while True:
        try:
            db = factory()
            try:
                tick(db, dt.datetime.now())
            finally:
                db.close()
        except Exception as e:  # noqa: BLE001 - 排程永不讓 app 掛掉
            log.error("auto mail tick failed：%s", safe_error(e))
        time.sleep(interval)


def start_scheduler(factory: Callable[[], Session], interval: int = 60) -> Optional[threading.Thread]:
    global _THREAD
    if thread_disabled():
        return None
    with _LOCK:
        if _THREAD is not None and _THREAD.is_alive():
            return _THREAD
        _THREAD = threading.Thread(target=_loop, args=(factory, interval), daemon=True, name="auto-mail")
        _THREAD.start()
        return _THREAD
