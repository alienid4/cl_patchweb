"""設定：DB 路徑等。正式機用環境變數 WEBVULN_DB_URL 指到 /opt/webvuln/data/vuln.db。"""
from __future__ import annotations

import os
from pathlib import Path

# 開發預設：APP/data/vuln.db（已 gitignore）。正式機用 env 覆蓋。
_DEFAULT_DB = Path(__file__).resolve().parents[1] / "data" / "vuln.db"

DB_URL: str = os.environ.get("WEBVULN_DB_URL") or f"sqlite:///{_DEFAULT_DB.as_posix()}"


def default_db_path() -> Path:
    return _DEFAULT_DB


def _db_parent() -> Path:
    """DB 所在資料夾（附件預設放這底下的 uploads/，跟 vuln.db 同處＝正式機可寫的 data 目錄）。"""
    if DB_URL.startswith("sqlite:///"):
        return Path(DB_URL[len("sqlite:///"):]).parent
    return _DEFAULT_DB.parent


# 申請佐證文件的實體儲存目錄；正式機可用 WEBVULN_UPLOAD_DIR 覆寫
UPLOAD_DIR: Path = Path(os.environ.get("WEBVULN_UPLOAD_DIR") or (_db_parent() / "uploads"))
# 允許的附件副檔名與單檔上限
UPLOAD_ALLOWED_EXT = {".pdf", ".doc", ".docx", ".xls", ".xlsx", ".png", ".jpg", ".jpeg", ".zip", ".txt", ".csv"}
UPLOAD_MAX_BYTES: int = int(os.environ.get("WEBVULN_UPLOAD_MAX_MB", "20")) * 1024 * 1024


# 線上備份「連續幾秒沒有進度就中斷」（P15-A）。0＝不設期限。120 是建議值；
# 實際值以環境變數優先，沒設就用系統設定畫面的值（appsettings.backup_stall_seconds）。
BACKUP_STALL_DEFAULT: int = 120
# 開機資料轉換另外的上限（0＝不限也照套用，開機不能無限等）：套版腳本啟動後只等 180 秒（HEALTH_WAIT），
# 超過會判失敗並自動退回；取 120，保留 60 秒給其餘啟動工作。
BACKUP_STALL_BOOT_MAX: int = 120


def _parse_seconds(raw):
    try:
        n = int(str(raw).strip())
    except (TypeError, ValueError):
        return None
    return n if n >= 0 else None


BACKUP_STALL_SECONDS_ENV_RAW = os.environ.get("WEBVULN_BACKUP_STALL_SECONDS")
BACKUP_STALL_SECONDS_ENV = _parse_seconds(BACKUP_STALL_SECONDS_ENV_RAW)   # 不合法＝None，改用畫面上的值


# 申請作業提前期（天）：到期前多久就該進入申請程序。過了「行動線」還沒動＝註定逾期。
# 預設全域 30 天，可用 env 覆寫；可依嚴重度覆寫（短 SLA 的 Critical 會早早觸發＝立即行動）。
APPLICATION_LEAD_DAYS: int = int(os.environ.get("WEBVULN_LEAD_DAYS", "30"))

# 依嚴重度覆寫，例如 {"Critical": 14}；預設空＝全部用 APPLICATION_LEAD_DAYS
_SEV_LEAD_ENV = os.environ.get("WEBVULN_LEAD_DAYS_BY_SEV", "")


def _parse_sev_lead(raw: str) -> dict:
    out: dict[str, int] = {}
    for pair in raw.split(","):
        if ":" in pair:
            k, v = pair.split(":", 1)
            try:
                out[k.strip()] = int(v)
            except ValueError:
                pass
    return out


SEVERITY_LEAD_DAYS: dict = _parse_sev_lead(_SEV_LEAD_ENV)


def lead_days(severity) -> int:
    return SEVERITY_LEAD_DAYS.get(severity, APPLICATION_LEAD_DAYS)


# SLA 政策天數（各嚴重度應在幾天內修補）。可用 env WEBVULN_SLA_DAYS 覆寫，如 "Critical:7,High:30"。
_DEFAULT_SLA = {"Critical": 7, "High": 30, "Medium": 90, "Low": 180}
_sla_env = _parse_sev_lead(os.environ.get("WEBVULN_SLA_DAYS", ""))
SLA_POLICY_DAYS: dict = {**_DEFAULT_SLA, **_sla_env}


def _truthy(v: str) -> bool:
    return str(v).strip().lower() in ("1", "true", "yes", "on")


# 維護用 kill-switch：整體停用寫入端點。
DISABLE_WRITE: bool = _truthy(os.environ.get("WEBVULN_DISABLE_WRITE", ""))

# 暫時取消密碼：免登入即可寫入（承辦推進等）。內部工具過渡期用；設 0/移除即恢復需登入。
# 仍會留 audit（記為『(未登入)』）。DISABLE_WRITE 優先：若維護停用，仍擋下。
# 注意：啟用 AD 登入(DB 設定)會覆蓋 NO_AUTH → 仍需登入（見 main._open_mode）。
NO_AUTH: bool = _truthy(os.environ.get("WEBVULN_NO_AUTH", ""))

# 緊急救援：強制免登入(＝Super Admin)，覆蓋一切(含已啟用的 AD)。只在被鎖在外面時用：
#   sudo systemctl stop webvuln; WEBVULN_FORCE_OPEN=1 ...run... 進設定改好再關掉。
FORCE_OPEN: bool = _truthy(os.environ.get("WEBVULN_FORCE_OPEN", ""))
# 正式機標記（W23）：設了就不准免登入——啟動時直接拒絕，執行中也不放行（含緊急救援開關）。
PRODUCTION: bool = os.environ.get("WEBVULN_ENV", "").strip().lower() in ("prod", "production", "正式")

# 驗證後端：local=本地帳號(pbkdf2)。日後 ad=AD/LDAP(架構已留 seam，見 security.authenticate)。
AUTH_BACKEND: str = os.environ.get("WEBVULN_AUTH_BACKEND", "local").strip().lower()

# session 有效時數；cookie 名稱
SESSION_TTL_HOURS: int = int(os.environ.get("WEBVULN_SESSION_TTL_HOURS", "12"))
SESSION_COOKIE: str = os.environ.get("WEBVULN_SESSION_COOKIE", "webvuln_session")

# cookie 是否標 Secure（正式機上 TLS 後設 1）
COOKIE_SECURE: bool = _truthy(os.environ.get("WEBVULN_COOKIE_SECURE", ""))

# 角色（三級，2026-10-04 定）：
#   super_admin 全系統最高權限（目前免登入 NO_AUTH 即視為此）
#   dept_admin  部門窗口：可在「自己部門」內調配負責人
#   user        一般：只能管自己的（owner＝自己）
ROLE_SUPER = "super_admin"
ROLE_DEPT_ADMIN = "dept_admin"
ROLE_USER = "user"
# 舊角色（相容保留）：admin≈super_admin、承辦≈dept_admin、viewer≈user
ROLE_ADMIN = "admin"
ROLE_STAFF = "承辦"
ROLE_VIEWER = "viewer"
ROLES = (ROLE_SUPER, ROLE_DEPT_ADMIN, ROLE_USER, ROLE_ADMIN, ROLE_STAFF, ROLE_VIEWER)

# 角色正規化：舊→新，判斷權限時統一比對
_ROLE_CANON = {ROLE_ADMIN: ROLE_SUPER, ROLE_STAFF: ROLE_DEPT_ADMIN, ROLE_VIEWER: ROLE_USER}


def canon_role(role: str) -> str:
    return _ROLE_CANON.get(role, role)
