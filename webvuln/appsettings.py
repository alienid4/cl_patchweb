"""系統設定存取（DB key-value，value 為 JSON）。AD 連線設定放這，Super Admin 於畫面編輯、免重部署。

AD 設定（key='ad'）欄位：
  enabled        是否啟用 AD 登入（false＝維持本地/免登入）
  servers        LDAP 伺服器 IP 清單（依序嘗試），例 ["10.0.0.1","10.0.0.2"]
  port           預設 389
  encryption     none | starttls | ldaps（預設 none）
  bind_style     upn | nt | dn（預設 upn）
  upn_suffix     UPN 後綴，例 corp.example.com（bind_style=upn 用）
  nt_domain      NT 網域，例 corp（bind_style=nt 用）
  dn_template    DN 樣板，含 {login}（bind_style=dn 用，少用）
  base_dn        搜尋基準 DN，例 DC=corp,DC=example,DC=com（讀 displayName/部門用）
  name_attr      顯示名屬性（預設 displayName）→ 對 Excel 負責人名
  dept_attr      部門屬性（預設 department）
  mail_attr      信箱屬性（預設 mail）→ 登入時存 User.email，供一鍵發送
  login_attr     以員編搜尋時比對的屬性（預設 sAMAccountName）
  super_admins   Super Admin 的員編清單
  emp_to_owner   {員編: 負責人名} 覆寫對照（displayName 對不上時補）

Email／SMTP 設定（key='email'，Super Admin 於畫面編輯）：見 EMAIL_DEFAULTS。
"""
from __future__ import annotations

import json
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from . import config
from .models import AppSetting

# LDAP 伺服器「站點預設」：公開 repo 不寫死內網 IP（資安）。由 Super Admin 於設定畫面填一次、存 DB。
# 站點名稱可當填寫提示；IP 留空，使用者填入後存進 DB（key='ldap_presets'），之後畫面即可用選的。
LDAP_SERVER_PRESETS = [
    {"site": "敦南", "ips": []},
    {"site": "內湖", "ips": []},
    {"site": "板橋", "ips": []},
]

AD_DEFAULTS: dict[str, Any] = {
    "enabled": False,
    "servers": [],   # 由設定畫面填（公開 repo 不寫死內網 IP）
    "port": 389,
    "encryption": "none",
    "bind_style": "upn",
    "upn_suffix": "",
    "nt_domain": "",
    "dn_template": "",
    "base_dn": "",
    "name_attr": "displayName",
    "dept_attr": "department",
    "mail_attr": "mail",
    "login_attr": "sAMAccountName",
    "emp_attr": "employeeID",   # 員編屬性（V2.114）：AD 登入時讀這個屬性當員編寫進名錄；讀不到就不寫
    "super_admins": [],
    "emp_to_owner": {},
}

# Email／SMTP 設定（一鍵發送催辦）。公司為免認證內部 relay，故不收密碼。
#   enabled        是否啟用一鍵發送（false＝發送鈕擋下）
#   smtp_host      relay 主機（例 mailrelay.corp）
#   smtp_port      預設 25
#   use_tls        是否 STARTTLS（內部 relay 多為 false）
#   from_default   寄件者本人無信箱時的系統預設寄件人（也作信封寄件人）
#   subject_prefix 主旨前綴
#   cc_self        每封副本給操作者本人
#   include_overdue 納入逾期未結
#   include_soon   納入近期到期
#   soon_days      近期到期天數門檻
#   global_fallback 查無負責人與部門窗口信箱時，統一轉寄給（選填）
#   copy_to        系統總備份信箱：每封都密件備份一份（免登入時操作者無信箱，靠這個留底可核對）
EMAIL_DEFAULTS: dict[str, Any] = {
    "enabled": False,
    "smtp_host": "",
    "smtp_port": 25,
    "use_tls": False,
    "from_default": "",
    "subject_prefix": "【弱點修補提醒】",
    "cc_self": True,
    "include_overdue": True,
    "include_soon": False,
    "soon_days": 30,
    "global_fallback": "",
    "copy_to": "",
    "site_url": "",   # 系統網址（每週報告信裡放直達連結用，例 http://10.30.0.1:3100）
}

# 一般系統設定（Super Admin 畫面可調、存 DB、免重部署）。
#   session_ttl_hours  登入 session 有效時數（預設 12；改這裡只影響「新登入」）
#   submit_stale_days  送審中（等核准）超過幾天算「送審逾時」（預設 14；1～180）（2026-10-19）
#   backup_stall_seconds       線上備份連續幾秒沒有進度就中斷（P15-A；0＝不設期限；環境變數
#                              WEBVULN_BACKUP_STALL_SECONDS 有設時以它為準；開機轉換另受 BACKUP_STALL_BOOT_MAX 限制）
#   backup_alert_repeat_hours  備份卡住的告警信，幾小時內只寄一次；畫面告警條也顯示這麼久
GENERAL_DEFAULTS: dict[str, Any] = {
    "backup_stall_seconds": config.BACKUP_STALL_DEFAULT,
    "backup_alert_repeat_hours": 24,
    "session_ttl_hours": 12,
    "submit_stale_days": 14,
    "confirm_stale_days": 14,   # 資安已確認結案超過幾天 Excel 仍未結案 → 確認逾期未更新（2026-10-28；1～180）
    "directory_stale_days": 35,  # 員工名錄超過幾天沒匯入 AD 名單 → 挑選器提醒（V2.114；1～365）
    # 允許的信箱網域（V2.114）：手動新增名錄、群組信箱、部門窗口只能用這些網域。
    # None＝沒設定過 → 用名錄（AD 匯入）現有信箱的網域；[]＝不限制（設定畫面會警告）
    "allowed_email_domains": None,
}

# 各數值設定的合理範圍（防誤填 0 或天文數字）
_GENERAL_RANGES = {"session_ttl_hours": (1, 720), "submit_stale_days": (1, 180), "confirm_stale_days": (1, 180),
                   "directory_stale_days": (1, 365), "backup_stall_seconds": (0, 86400),
                   "backup_alert_repeat_hours": (1, 720)}


def _is_negative(v) -> bool:
    try:
        return float(v) < 0   # 用 float：-0.5 取整會變 0（＝不限）
    except (TypeError, ValueError):
        return False


def _clamp_general(cfg: dict) -> dict:
    # 負數不可收斂成 0（0＝不設期限，等於關掉保護）→ 回預設值
    if _is_negative(cfg.get("backup_stall_seconds")):
        cfg["backup_stall_seconds"] = GENERAL_DEFAULTS["backup_stall_seconds"]
    for k, (lo, hi) in _GENERAL_RANGES.items():
        try:
            cfg[k] = max(lo, min(hi, int(cfg[k])))
        except (TypeError, ValueError):
            cfg[k] = GENERAL_DEFAULTS[k]
    return cfg


def get_json(session: Session, key: str, default: Any = None) -> Any:
    row = session.execute(select(AppSetting).where(AppSetting.key == key)).scalars().first()
    if not row or not row.value:
        return default
    try:
        return json.loads(row.value)
    except (ValueError, TypeError):
        return default


def set_json(session: Session, key: str, value: Any, commit: bool = True) -> None:
    row = session.execute(select(AppSetting).where(AppSetting.key == key)).scalars().first()
    payload = json.dumps(value, ensure_ascii=False)
    if row:
        row.value = payload
    else:
        session.add(AppSetting(key=key, value=payload))
    if commit:   # False＝併入呼叫者的交易，由呼叫者 commit
        session.commit()


def get_ldap_presets(session: Session) -> list[dict]:
    """站點→IP 預設（存 DB，可編輯；公開 repo 不放內網 IP）。沒存過就回站名、IP 空。"""
    saved = get_json(session, "ldap_presets", None)
    if isinstance(saved, list) and saved:
        return saved
    return [dict(p) for p in LDAP_SERVER_PRESETS]


def set_ldap_presets(session: Session, presets: list) -> list:
    clean = []
    for p in (presets or []):
        if isinstance(p, dict) and p.get("site"):
            ips = p.get("ips") or []
            if isinstance(ips, str):
                ips = [x.strip() for x in ips.replace(",", " ").split() if x.strip()]
            clean.append({"site": str(p["site"]), "ips": [str(x).strip() for x in ips if str(x).strip()]})
    set_json(session, "ldap_presets", clean)
    return clean


def get_ad_config(session: Session) -> dict:
    """AD 設定（預設值 + DB 覆寫）。敏感欄位不含密碼（AD 登入靠使用者自己的帳密，系統不存）。"""
    cfg = dict(AD_DEFAULTS)
    saved = get_json(session, "ad", {}) or {}
    if isinstance(saved, dict):
        cfg.update(saved)
    return cfg


def ad_config_corrupt(session: Session) -> bool:
    """AD 設定那一列存在、但讀不出設定（JSON 壞掉或不是物件）。列不存在＝沒設定過，不算壞。
    get_ad_config 遇到壞列會回預設值（未啟用），登入閘門要靠這支分辨。"""
    row = session.execute(select(AppSetting).where(AppSetting.key == "ad")).scalars().first()
    if row is None:
        return False
    try:
        return not isinstance(json.loads(row.value), dict)
    except (ValueError, TypeError):
        return True


def set_ad_config(session: Session, patch: dict) -> dict:
    """部分更新 AD 設定；回傳更新後的完整設定。"""
    cfg = get_ad_config(session)
    for k, v in (patch or {}).items():
        if k in AD_DEFAULTS:
            cfg[k] = v
    # 只存與預設不同的鍵？為簡單起見存完整一份（不含未知鍵）
    clean = {k: cfg[k] for k in AD_DEFAULTS}
    set_json(session, "ad", clean)
    return clean


def get_general_config(session: Session) -> dict:
    """一般系統設定（session 時數等）；預設值 + DB 覆寫。"""
    cfg = dict(GENERAL_DEFAULTS)
    saved = get_json(session, "general", {}) or {}
    if isinstance(saved, dict):
        cfg.update({k: saved[k] for k in saved if k in GENERAL_DEFAULTS})
    # 合理範圍：session 1~720 小時、送審逾時 1~180 天
    return _clamp_general(cfg)


def backup_stall_seconds(session: Session) -> int:
    """這次備份要用的期限：環境變數優先，其次系統設定；設定讀不到（資料庫忙）就用預設。"""
    if config.BACKUP_STALL_SECONDS_ENV is not None:
        return config.BACKUP_STALL_SECONDS_ENV
    try:
        return get_general_config(session)["backup_stall_seconds"]
    except Exception:  # noqa: BLE001
        session.rollback()
        return config.BACKUP_STALL_DEFAULT


_DOMAIN_RE = __import__("re").compile(r"^(?=.{1,200}$)[A-Za-z0-9](?:[A-Za-z0-9\-]{0,61}[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9\-]{0,61}[A-Za-z0-9])?)+$")


def clean_domains(v) -> list:
    """「允許的信箱網域」：逗號／空白分隔或清單 → 小寫網域清單；格式錯就丟 ValueError。"""
    if v is None:
        return []
    items = v if isinstance(v, list) else __import__("re").split(r"[,;\s]+", str(v))
    out = []
    for d in items:
        d = str(d or "").strip().lstrip("@").lower()
        if not d:
            continue
        if not _DOMAIN_RE.match(d):
            raise ValueError("信箱網域格式不正確：%s" % d)
        if d not in out:
            out.append(d)
    return out[:50]


def set_general_config(session: Session, patch: dict) -> dict:
    if _is_negative((patch or {}).get("backup_stall_seconds")):
        raise ValueError("秒數不能是負數；0 代表不設期限")
    cfg = get_general_config(session)
    for k, v in (patch or {}).items():
        if k == "allowed_email_domains":
            cfg[k] = clean_domains(v)
        elif k in GENERAL_DEFAULTS:
            cfg[k] = v
    clean = _clamp_general({k: cfg[k] for k in GENERAL_DEFAULTS})
    set_json(session, "general", clean)
    return clean


def get_email_config(session: Session) -> dict:
    """Email／SMTP 設定（預設值 + DB 覆寫）。不含密碼（relay 免認證）。"""
    cfg = dict(EMAIL_DEFAULTS)
    saved = get_json(session, "email", {}) or {}
    if isinstance(saved, dict):
        cfg.update({k: saved[k] for k in saved if k in EMAIL_DEFAULTS})
    return cfg


def set_email_config(session: Session, patch: dict) -> dict:
    """部分更新 Email 設定；回傳更新後的完整設定。"""
    cfg = get_email_config(session)
    for k, v in (patch or {}).items():
        if k in EMAIL_DEFAULTS:
            cfg[k] = v
    clean = {k: cfg[k] for k in EMAIL_DEFAULTS}
    # 型別收斂：埠與天數轉 int、布林收斂
    for intk in ("smtp_port", "soon_days"):
        try:
            clean[intk] = int(clean[intk])
        except (TypeError, ValueError):
            clean[intk] = EMAIL_DEFAULTS[intk]
    for bk in ("enabled", "use_tls", "cc_self", "include_overdue", "include_soon"):
        clean[bk] = bool(clean[bk])
    for sk in ("smtp_host", "from_default", "subject_prefix", "global_fallback", "copy_to", "site_url"):
        clean[sk] = str(clean[sk] or "").strip()
    set_json(session, "email", clean)
    return clean
