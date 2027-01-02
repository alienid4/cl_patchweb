"""FastAPI 進入點。查詢免登入；寫入需登入+稽核（W4，本地帳號，決策 writable-with-overlay）。"""
from __future__ import annotations

import logging
import re
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path

from urllib.parse import quote

import datetime as dt
import io
import json
from types import SimpleNamespace

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.middleware.gzip import GZipMiddleware
from typing import Annotated

from pydantic import BaseModel, ConfigDict, StringConstraints, ValidationError
from sqlalchemy import func, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session
from starlette._utils import get_route_path

from . import access, actors, backupalert, names, transfers, ad, adimport, appsettings, batchedit, deptmap, directory, identity, roles, tableimport, attachments, automail, cases, changes, config, export, importcheck, importer, logic, mailer, query, security
from .db import SessionLocal, init_db, safe_error
from .db import is_busy as _is_busy
from .dbbackup import BackupStalled, backup_sqlite
from .models import Attachment, AuditLog, BatchEdit, Case, DirectoryEntry, Finding, MailLog, MailRun, RoleGrant, SheetColumns, Transfer, User, UserSession
from .schemas import ImportIn, ImportResult, RecomputeIn

_FRONTEND = Path(__file__).resolve().parents[1] / "frontend"


def _refuse_open_production() -> None:
    """正式機設定成免登入就不啟動（W23）。"""
    if not config.PRODUCTION or not (config.NO_AUTH or config.FORCE_OPEN):
        return
    with SessionLocal() as db:
        if config.FORCE_OPEN or not appsettings.get_ad_config(db).get("enabled"):
            raise RuntimeError("正式機不允許免登入模式：請移除 WEBVULN_NO_AUTH／WEBVULN_FORCE_OPEN（或啟用 AD 登入）後再啟動")


@asynccontextmanager
async def lifespan(app: FastAPI):
    raw = config.BACKUP_STALL_SECONDS_ENV_RAW
    if raw and config.BACKUP_STALL_SECONDS_ENV is None:
        logging.getLogger(__name__).warning(
            "環境變數 WEBVULN_BACKUP_STALL_SECONDS=%r 不合法（要 0 以上的整數），忽略它，改用系統設定畫面的值", raw)
    init_db()
    _refuse_open_production()
    import threading
    threading.Thread(target=query.warm_snapshot_cache, daemon=True).start()   # 開機先算好開頁快照
    # 每週自動寄信排程（2026-10-27）：app 內建執行緒；WEBVULN_AUTO_MAIL_THREAD=0 可關（測試用）
    automail.start_scheduler(SessionLocal)
    yield


app = FastAPI(title="CL_WebVuln 弱點彙總（網頁版）", version="0.1.0", lifespan=lifespan)
# 回應壓縮：開頁快照 ~5MB 的長文字(Description/Plugin Output)壓縮後約剩兩成，下載最花時間的就是它
app.add_middleware(GZipMiddleware, minimum_size=1024)


# 會寄信的端點：遇忙時信可能已經寄出，不能叫人「稍候再試」。新增寄信端點要加進來
_MAIL_PATHS = frozenset({"/api/email-test", "/api/send-reminders", "/api/send-weekly",
                         "/api/auto-mail/test", "/api/auto-mail/test-run", "/api/auto-mail/run-now",
                         "/api/mail-runs/{id}/resume"})


@app.exception_handler(OperationalError)
async def _db_busy(request: Request, exc: OperationalError):
    """寫入鎖等超過 busy_timeout、端點自己沒接住 → 503 請使用者稍後再試。其他資料庫錯誤照舊往外丟。"""
    if not _is_busy(exc):
        raise exc
    # 只記路由樣板與原始訊息，不記 SQL 參數（可能有帳號、IP 等個資）
    path = getattr(request.scope.get("route"), "path", "?")
    logging.getLogger(__name__).warning("資料庫忙碌，回 503：%s %s（%s）", request.method, path, exc.orig)
    if getattr(request.state, "run_opened", None) is not None:   # 已接上寄送旗標的請求
        return _mail_busy(request.state)
    detail = ("系統忙碌：信件可能已經寄出，請先到寄送紀錄確認，不要直接重寄" if path in _MAIL_PATHS
              else "系統忙碌，請稍候再試")
    return JSONResponse(status_code=503, content={"detail": detail})


_MAIL_BUSY_SENT = mailer.MAIL_BUSY_SENT        # 與命令列週報共用同一組訊息
_MAIL_BUSY_LOCKED = mailer.MAIL_BUSY_LOCKED
_MAIL_BUSY_BEFORE = mailer.MAIL_BUSY_BEFORE


def _mail_busy(state) -> JSONResponse:
    """寄信請求遇忙的三種 503（P18 設計 2.3）。只用本次請求記在記憶體的旗標與筆數，不查資料庫。"""
    p = state.send_progress
    counts = {k: p.get(k, 0) for k in ("sent", "pending", "uncertain", "failed", "in_flight")}
    if state.send_started:
        code = "busy_after_send"
        detail = _MAIL_BUSY_SENT + "（已寄 %d、未寄 %d、不確定 %d%s）" % (
            counts["sent"], counts["pending"] + counts["failed"], counts["uncertain"],
            "、寄送中 %d" % counts["in_flight"] if counts["in_flight"] else "")
    elif state.run_opened:
        code, detail = "busy_locked", _MAIL_BUSY_LOCKED
    else:
        code, detail = "busy_before_send", _MAIL_BUSY_BEFORE
    return JSONResponse(status_code=503, content={"detail": detail, "code": code,
                                                  "run_id": getattr(state, "run_id", None), "counts": counts})


def _send_hooks(request: Request) -> automail.SendHooks:
    """在本次請求上掛寄送旗標，回傳給寄信函式回報進度。"""
    st = request.state
    st.run_opened, st.send_started, st.run_id, st.send_progress = False, False, None, {}

    def _opened(run_id: int) -> None:
        st.run_opened, st.run_id = True, run_id

    def _started() -> None:
        st.send_started = True

    return automail.SendHooks(on_opened=_opened, on_send_start=_started, progress=st.send_progress)


@app.middleware("http")
async def _sheet_scope(request: Request, call_next):
    """?sheet=<工作表名> → 這個請求的所有統計只算那張表（見 query.SHEET_SCOPE）。"""
    tok = query.SHEET_SCOPE.set(request.query_params.get("sheet") or None)
    try:
        return await call_next(request)
    finally:
        query.SHEET_SCOPE.reset(tok)


# 非免登入模式下，只有這幾支不用登入就能呼叫；其餘 /api/ 一律要登入（中介層擋，新端點預設就擋住）
_PUBLIC_API = frozenset({"/api/health", "/api/login", "/api/logout", "/api/me"})
# FastAPI 內建的 API 說明頁：非免登入模式一律 404。不用 docs_url=None，因為 AD 登入是啟動後在設定畫面開的
_API_DOCS = frozenset({app.docs_url, app.redoc_url, app.openapi_url, app.swagger_ui_oauth2_redirect_url})


# 純一般使用者（只有 R5）拿掉的功能，後端一併 403（W80，使用者 2027-01-02：只看自己的弱點，其他都看不到）。
# 總覽／週報／查核／批次比較／查同部門落點／貼上申請表／其他功能裡的紀錄／轉單／名錄搜尋。回報與許願池保留。
_PERSONAL_BLOCKED = re.compile(
    r"/api/(summary|owner-summary|ranking|sla|matrix|stage-stats|sheets|report|close-stats|trend|reconcile|batches|cases"
    r"|dept-query|my-activity|directory/search|directory/departments"
    r"|(compare|table-import|transfers)(/.*)?)/?")
_PERSONAL_DENIED = "權限不足：一般使用者只能看自己名下的弱點"
_NOT_MINE = "（已不在你名下）"


@app.middleware("http")
async def _view_scope(request: Request, call_next):
    """登入者能看的範圍（見 access.Scope／query.VIEW_SCOPE）；沒登入又不是免登入模式 → 401。只套在 /api/；非免登入模式另外關掉說明頁。"""
    sc = None
    path = get_route_path(request.scope)   # 跟路由比對同一個路徑；request.url.path 會帶子路徑前綴（--root-path）
    is_docs = path in _API_DOCS
    if is_docs or path.startswith("/api/"):
        gen = app.dependency_overrides.get(get_db, get_db)()   # 走同一個 get_db（測試覆寫也吃得到）
        db = next(gen)
        try:
            if not _open_mode(db):
                if is_docs:
                    return JSONResponse(status_code=404, content={"detail": "Not Found"})
                user = security.get_session_user(db, request.cookies.get(config.SESSION_COOKIE))
                if user is None and path not in _PUBLIC_API:
                    return JSONResponse(status_code=401, content={"detail": "請先登入"})
                perm = None if user is None else access.perm_for(db, user)
                sc = None if perm is None else perm.scope
                if perm is not None and perm.personal_only:
                    if _PERSONAL_BLOCKED.fullmatch(path):
                        return JSONResponse(status_code=403, content={"detail": _PERSONAL_DENIED})
                    request.state.personal_only = True
        finally:
            gen.close()
    tok = query.VIEW_SCOPE.set(sc)
    try:
        return await call_next(request)
    finally:
        query.VIEW_SCOPE.reset(tok)


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def _client_ip(request: Request) -> str | None:
    return request.client.host if request.client else None


def current_user(request: Request, db: Session = Depends(get_db)) -> User | None:
    """讀 cookie 取登入者；未登入回 None（讀取端點不強制）。"""
    token = request.cookies.get(config.SESSION_COOKIE)
    return security.get_session_user(db, token)


def require_login(user: User | None = Depends(current_user)) -> User:
    if user is None:
        raise HTTPException(status_code=401, detail="請先登入")
    return user


class _AnonUser:
    """免登入模式用的匿名身分（＝Super Admin）；audit 會記成『(未登入)』。"""
    username = "(未登入)"
    role = config.ROLE_SUPER
    display_name = "(未登入)"
    department = None
    email = None


_last_open: bool | None = None   # 上一次成功讀 AD 設定得到的 _open_mode 結果；只放記憶體，None＝還沒讀到過


def _open_mode(db: Session) -> bool:
    """是否『免登入』：env NO_AUTH 開、且『未啟用 AD 登入』。
    啟用 AD 登入(設定畫面) → 一律需登入（DB 開關為主，覆蓋 env 的過渡設定）。
    WEBVULN_FORCE_OPEN=1 為緊急救援，強制免登入、覆蓋一切(含 AD)。正式機（WEBVULN_ENV=production）一律不免登入。"""
    if config.PRODUCTION:
        return False
    if config.FORCE_OPEN:
        return True
    if not config.NO_AUTH:
        return False
    global _last_open
    try:
        if appsettings.ad_config_corrupt(db):
            logging.getLogger(__name__).warning("AD 設定內容損壞，要求登入；請用最高管理員登入後重新儲存")
            is_open = False
        else:
            is_open = not appsettings.get_ad_config(db).get("enabled")
    except Exception:  # noqa: BLE001 - 沿用上一次讀到的值；從沒讀到過就要求登入
        logging.getLogger(__name__).warning("讀不到 AD 設定，%s", "沿用上一次的值" if _last_open is not None
                                            else "從沒讀到過，要求登入", exc_info=True)
        return bool(_last_open)
    _last_open = is_open
    return is_open


def require_view(user: User | None = Depends(current_user), db: Session = Depends(get_db)) -> User:
    """看／下載附件：需登入；免登入模式比照內部開放。"""
    if _open_mode(db):
        return user or _AnonUser()
    if user is None:
        raise HTTPException(status_code=401, detail="請先登入")
    return user


def require_write_role(user: User | None = Depends(current_user), db: Session = Depends(get_db)) -> User:
    """可寫入端點：需登入或免登入模式。能改哪些由各端點的「範圍檢查」決定。唯讀角色（R2／R3）直接擋。"""
    if config.DISABLE_WRITE:
        raise HTTPException(status_code=503, detail="寫入維護中（暫停）")
    if _open_mode(db):
        return user or _AnonUser()
    if user is None:
        raise HTTPException(status_code=401, detail="請先登入")
    if not access.perm_for(db, user).can_write:
        raise HTTPException(status_code=403, detail=_NO_DEPT_DENIED if _window_without_dept(user)
                            else "權限不足：你的角色只能看、不能修改資料")
    return user


def require_super(user: User | None = Depends(current_user), db: Session = Depends(get_db)) -> User:
    """系統級動作(匯入、清除、AD 設定)：僅 Super Admin（免登入過渡期比照）。"""
    if config.DISABLE_WRITE:
        raise HTTPException(status_code=503, detail="寫入維護中（暫停）")
    if _open_mode(db):
        return user or _AnonUser()
    if user is None:
        raise HTTPException(status_code=401, detail="請先登入")
    if config.canon_role(user.role) != config.ROLE_SUPER:
        raise HTTPException(status_code=403, detail="需最高權限（Super Admin）")
    return user


def require_real_user(user: User | None = Depends(current_user)) -> User:
    """名錄搜尋／群組／部門窗口設定：一定要真的登入（免登入模式的匿名身分也不行，V2.113）。"""
    if user is None or isinstance(user, _AnonUser):
        raise HTTPException(status_code=401, detail="請先登入（此功能需實際登入）")
    return user


def require_real_super(user: User = Depends(require_real_user)) -> User:
    if config.DISABLE_WRITE:
        raise HTTPException(status_code=503, detail="寫入維護中（暫停）")
    if config.canon_role(user.role) != config.ROLE_SUPER:
        raise HTTPException(status_code=403, detail="需最高權限（Super Admin）")
    return user


_REASSIGN_DENIED = "負責人和部門只有部門窗口或弱點管理員能改"
_NO_DEPT_DENIED = "你的帳號沒有設定部門，請找管理員設定"
_NOT_WRITTEN_DENIED = "沒有權限，這筆沒有寫入"


def _window_without_dept(user) -> bool:
    """部門窗口但帳號沒有部門：沒有任何部門範圍可言，不能當成「全部」（P20）。"""
    return config.canon_role(user.role) == config.ROLE_DEPT_ADMIN and not (user.department or "").strip()


def _may_reassign(db: Session, user) -> bool:
    return _open_mode(db) or access.perm_cached(db, user).can_send


def _reassigns(db: Session, user, body, f) -> bool:
    """這次存檔會不會換掉負責人（含同名換人）或部門；原樣送回不算。"""
    if body.set_owner:
        if names.collapse(body.owner) != names.collapse(f.owner):
            return True
        p = directory.by_pick(db, body.owner_pick)
        if p is not None and p.employee_id and p.employee_id not in (f.owner_emp, access.user_emp(db, user)):
            return True
    return bool(body.set_department) and names.collapse(body.department) != names.collapse(f.department)


def _picked_person(chk):
    """這次存檔指定了名錄上的哪一位（W18）：directory.check_owner 驗過（同名、啟用中）的那一位。"""
    return chk.get("person") if chk else None


def _scope_ok(user, finding, db) -> bool:
    """此使用者可否改這筆弱點（見 access.Perm.writes）。"""
    return _open_mode(db) or access.perm_cached(db, user).writes(finding.owner, finding.department, finding.owner_emp)


def _rows_scope_ok(user, rows, db) -> bool:
    """批次用：同一弱點身分的每一列都在權限內才算（改一次會寫到每一列）。"""
    return all(_scope_ok(user, f, db) for f in rows)


def _key_ok(user, rows, db) -> bool:
    """單筆修改與附件：最新一批同弱點身分的每一列都要在權限內；
    最新一批已經沒有這個身分時，只有超管／免登入可以。"""
    if rows:
        return _rows_scope_ok(user, rows, db)
    return _open_mode(db) or config.canon_role(getattr(user, "role", "")) == config.ROLE_SUPER


def _require_key(user, rows, db):
    if not _key_ok(user, rows, db):
        raise HTTPException(status_code=403, detail="權限不足：只能處理你負責（或你部門）的弱點")


def _can_read(user, rows, db) -> bool:
    """看歷程／附件：最新一批同身分的每一列都在「看得到」的範圍；最新一批已沒有 → 只有全公司範圍的人。"""
    if _open_mode(db):
        return True
    perm = access.perm_cached(db, user)
    if perm.view_all:
        return True
    return bool(rows) and all(perm.reads(f.owner, f.department, f.owner_emp) for f in rows)


def _require_read(user, rows, db):
    if not _can_read(user, rows, db):
        raise HTTPException(status_code=403, detail="權限不足：只能查看你看得到範圍內的弱點")


def _actor_now(db: Session, user):
    """逐筆寫入中途的操作者現況（access.live_user）；None＝已停用，剩下的都不能寫。免登入模式不變。"""
    return user if user is None or _open_mode(db) else access.live_user(db, user)


def _scope_ok_now(db: Session, user, finding) -> bool:
    actor = _actor_now(db, user)
    return actor is not None and _scope_ok(actor, finding, db)


def _transfer_ok_now(db: Session, user, finding) -> bool:
    """轉單／處理轉單的那一筆：除了範圍，現在還要有轉單（改派）權。"""
    actor = _actor_now(db, user)
    return actor is not None and _may_reassign(db, actor) and _scope_ok(actor, finding, db)


def _locked_rows(db: Session, key: str) -> list:
    """拿寫入鎖後重讀最新一批這個身分的各列（呼叫端要在同一個交易寫完並 commit／rollback）。"""
    batchedit.lock_for_write(db)
    db.expire_all()
    return _latest_rows(db).get(key) or []


@contextmanager
def _one_write(db: Session):
    """單筆寫入的交易外框：任何錯誤都 rollback；資料庫忙碌回白話訊息。"""
    try:
        yield
    except ValueError as e:
        db.rollback()
        raise HTTPException(status_code=400, detail=str(e))
    except OperationalError:
        db.rollback()
        logging.getLogger(__name__).exception("寫入失敗")
        raise HTTPException(status_code=503, detail="資料庫忙碌，這次沒有寫入，請稍後再試")
    except Exception:
        db.rollback()
        raise


_SAFE_TARGETS = ("batch", "transfer", "count", "week")   # 後面只有編號


def _mask_target(target):
    """log 用：owner:／mail:／user: 等後段可能是姓名、員編、主機，遮掉。"""
    head, sep, _ = (target or "").partition(":")
    return target if not sep or head in _SAFE_TARGETS else head + ":***"


def _audit_after_commit(db: Session, *, swallow_all: bool = False, **entry) -> bool:
    """主動作（寄信、commit）完成後寫操作紀錄；遇忙不能回 503（使用者重做會重複寄信／重複匯入），
    記 log 後回 True＝紀錄未寫入。swallow_all＝原本就任何資料庫錯誤都照回結果的批次端點。"""
    try:
        security.log_audit(db, **entry)
        return False
    except OperationalError as e:
        if not (swallow_all or _is_busy(e)):
            raise
        db.rollback()
        # 稽核要查得到是誰做的 → 記帳號；不記姓名、信箱、detail，也不記 SQL 參數
        logging.getLogger(__name__).error("操作紀錄未寫入：username=%s action=%s target=%s（%s）",
                                          entry.get("username"), entry.get("action"),
                                          _mask_target(entry.get("target")), e.orig)
        return True


@app.get("/api/health")
def health(db: Session = Depends(get_db)):
    """健康檢查（免登入，外部監控如 WhatsUp 輪詢）。auto_mail 只給狀態欄位，不含姓名／信箱（V2.109）：
    overdue_unsent＝本週已過補寄截止、正式寄送還沒完成；alerts_undelivered＝告警信還沒寄出的件數。"""
    out = {"status": "ok"}
    try:
        out["auto_mail"] = automail.health_status(db, dt.datetime.now())
    except Exception:  # noqa: BLE001 - 健康檢查本身不能因此失敗
        db.rollback()
        out["auto_mail"] = {"error": "unavailable"}
    return out


# ── 登入 ──
class LoginIn(BaseModel):
    username: str
    password: str


@app.post("/api/login")
def api_login(body: LoginIn, request: Request, response: Response, db: Session = Depends(get_db)):
    user, reason = security.authenticate_detail(db, body.username, body.password, _client_ip(request))
    if user is None:
        security.log_audit(db, username=body.username, action="login_failed",
                           detail=reason, ip=_client_ip(request))
        raise HTTPException(status_code=401, detail=reason or "帳號或密碼錯誤")
    token = security.create_session(db, user)
    response.set_cookie(
        config.SESSION_COOKIE, token, httponly=True, samesite="lax",
        secure=config.COOKIE_SECURE, max_age=security.session_ttl_hours(db) * 3600,
    )
    _audit_after_commit(db, username=user.username, action="login", ip=_client_ip(request))
    attrs = getattr(user, "_ad_attrs", None)
    if attrs is not None:   # AD 登入 → 員工名錄同步（V2.114）；失敗記 log＋計數，不擋登入
        try:
            directory.sync_login(db, attrs, user.username, _client_ip(request))
            _check_role_changes(db)
        except Exception as e:  # noqa: BLE001
            db.rollback()
            import logging
            logging.getLogger("webvuln.directory").exception("AD 登入寫名錄失敗：%s", user.username)
            directory.record_login_failure(db, "%s：%s" % (user.username, safe_error(e)))
    return {"username": user.username, "display_name": user.display_name, "role": user.role}


@app.post("/api/logout")
def api_logout(request: Request, response: Response, db: Session = Depends(get_db)):
    token = request.cookies.get(config.SESSION_COOKIE)
    user = security.get_session_user(db, token)
    security.revoke_session(db, token)
    response.delete_cookie(config.SESSION_COOKIE)
    if user:
        _audit_after_commit(db, username=user.username, action="logout", ip=_client_ip(request))
    return {"ok": True}


def _online_count(db: Session) -> int:
    """目前登入人數＝有未過期 session 的不重複使用者數。"""
    try:
        return db.execute(select(func.count(func.distinct(UserSession.user_id)))
                          .where(UserSession.expires_at > dt.datetime.now())).scalar() or 0
    except Exception:  # noqa: BLE001
        return 0


@app.get("/api/me")
def api_me(user: User | None = Depends(current_user), db: Session = Depends(get_db)):
    # open_write：伺服器目前是否免登入即可寫入（WEBVULN_NO_AUTH）→ 前端據此顯示操作鈕
    online = _online_count(db)
    open_mode = _open_mode(db)
    if user is None:
        return {"authenticated": False, "open_write": open_mode, "is_super": open_mode, "online": online}
    role = config.canon_role(user.role)
    perm = access.perm_for(db, user)
    alerts = len(roles.pending(db)) if perm.write_all else 0
    return {"authenticated": True, "username": user.username,
            "role_alerts": alerts,
            "todo": {"roles": alerts, "unresolved": len(identity.unresolved(db)) + len(directory.disabled_owner_rows(db))}
            if perm.write_all else None,
            "roles": list(perm.roles), "home": perm.home,
            "personal_only": not open_mode and perm.personal_only,
            "can_write": open_mode or perm.can_write, "can_send": open_mode or perm.can_send,
            "can_export_all": open_mode or perm.can_export_all,
            "read_departments": None if (open_mode or perm.view_all) else sorted(perm.read_depts),
            "display_name": user.display_name, "role": role,
            "department": user.department, "open_write": open_mode,
            "is_super": open_mode or role == config.ROLE_SUPER, "online": online,
            "weekly_report": bool(getattr(user, "weekly_report", False))}


@app.post("/api/import", response_model=ImportResult)
def import_data(payload: ImportIn, request: Request, db: Session = Depends(get_db),
                user: User = Depends(require_super)):
    """收前端解析好的一批 finding → 存成新快照，舊快照退位。
    匯入＝覆蓋最新快照，屬寫入：需登入（承辦/管理員），免登入模式才放行；動作留稽核。
    V2.110：檔名資料日期（VYYYYMMDD）比目前最新一批舊 → 409，要 confirm_older=true 才覆蓋；
    回傳匯入檢核報告（不擋匯入，同存在批次上）。"""
    # 要使用者明確確認的兩種狀況（V2.110）：舊檔覆蓋新資料、上一批有的工作表這次不見／0 筆
    older = importcheck.older_conflict(db, payload.source_file)
    missing = importcheck.missing_sheets_conflict(db, payload.findings, payload.sheet_columns)
    cur = query.latest_batch(db)
    cur_id = cur.id if cur else None
    unconfirmed = (older and not payload.confirm_older) or (missing and not payload.confirm_missing_sheets)
    confirming = payload.confirm_older or payload.confirm_missing_sheets
    if unconfirmed:
        msgs = []
        if older:
            msgs.append(f"這份檔案的資料日期（{older['new_date']}）比目前使用中的（{older['latest_date']}，"
                        f"{older['latest_file']}）舊")
        if missing:
            msgs.append("上一批有的工作表這次不見了：" + "、".join(f"{m['sheet']}（上次 {m['prev_rows']} 筆）" for m in missing))
        raise HTTPException(status_code=409, detail={
            "code": "older_file" if older else "sheets_missing",
            "message": "；".join(msgs) + "。確定要匯入嗎？",
            "older": older, "sheets_missing": missing,
            "latest_batch_id": cur_id,
            **(older or {})})
    if confirming and payload.expected_latest_batch_id != cur_id:
        raise HTTPException(status_code=409, detail={
            "code": "latest_changed", "latest_batch_id": cur_id,
            "message": "你確認之後，目前資料剛被換過（有人匯入或刪批），請重新匯入一次再確認"})
    uname = user.username   # create_batch 會結束目前交易，之後不靠 ORM 物件
    try:
        batch = importer.create_batch(
            db, payload, older=older,
            sheets_missing=missing,
            **({"expected_latest": payload.expected_latest_batch_id} if confirming else {}))
    except importcheck.LatestChanged:
        raise HTTPException(status_code=409, detail={
            "code": "latest_changed", "latest_batch_id": (query.latest_batch(db).id if query.latest_batch(db) else None),
            "message": "你確認之後，目前資料剛被換過（有人匯入或刪批），請重新匯入一次再確認"})
    except OperationalError:
        db.rollback()
        logging.getLogger(__name__).exception("匯入寫入失敗")
        raise HTTPException(status_code=503, detail="資料庫忙碌，請稍後再試")
    import threading
    threading.Thread(target=query.warm_snapshot_cache, daemon=True).start()   # 換了新批次 → 先算好開頁快照
    rep = batch.import_report or {}
    # 先取值：操作紀錄寫不進去時會 rollback，之後不靠 ORM 物件
    result = ImportResult(batch_id=batch.id, row_count=batch.row_count, is_latest=batch.is_latest, report=rep)
    result.audit_pending = _audit_after_commit(db, username=uname, action="import",
                       target=f"batch:{batch.id}",
                       detail=f"{payload.source_file or ''} {batch.row_count}筆"
                              + (f"；舊檔覆蓋已確認（{older['new_date']} < {older['latest_date']}）" if older else "")
                              + (f"；工作表不見已確認（{'、'.join(m['sheet'] for m in missing)}）" if missing else "")
                              + (f"；檢核 {rep.get('counts')}" if rep.get("counts") else ""),
                       ip=_client_ip(request))
    return result


def require_super_read(user: User | None = Depends(current_user), db: Session = Depends(get_db)):
    """只讀、但限 Super Admin（匯入檢核報告／重算來源）：維護開關不擋讀。"""
    if _open_mode(db):
        return user or _AnonUser()
    if user is None:
        raise HTTPException(status_code=401, detail="請先登入")
    if config.canon_role(user.role) != config.ROLE_SUPER:
        raise HTTPException(status_code=403, detail="需最高權限（Super Admin）")
    return user


@app.get("/api/import-report")
def api_import_report(batch_id: int | None = None, db: Session = Depends(get_db),
                      user=Depends(require_super_read)):
    """匯入檢核報告（V2.110）。不給 batch_id＝目前使用中的最新一批。"""
    from .models import ImportBatch
    b = db.get(ImportBatch, batch_id) if batch_id else query.latest_batch(db)
    if b is None:
        raise HTTPException(status_code=404, detail="找不到這批匯入")
    return {"batch_id": b.id, "source_file": b.source_file, "is_latest": bool(b.is_latest),
            "imported_at": b.imported_at.isoformat(timespec="minutes") if b.imported_at else None,
            "rules_version": b.rules_version, "report": b.import_report}


@app.get("/api/recompute/source")
def api_recompute_source(db: Session = Depends(get_db), user=Depends(require_super_read)):
    """規則版本重算用：最新一批每筆的原始列＋finding id（前端用同一套解析重算日期，見 importcheck）。"""
    return Response(content=json.dumps(importcheck.recompute_source(db), ensure_ascii=False, default=str).encode("utf-8"),
                    media_type="application/json")


@app.post("/api/recompute")
def api_recompute(body: RecomputeIn, request: Request, db: Session = Depends(get_db),
                  user: User = Depends(require_super)):
    """規則升版後，就地更新最新一批的衍生欄位（不新增批次；冪等，已是目前版本就不動）。"""
    try:
        r = importcheck.recompute(db, body.batch_id, body.rules_version, body.items,
                                  username=user.username, ip=_client_ip(request))   # 稽核在同一交易內寫
    except importcheck.RecomputeInvalid as e:
        raise HTTPException(status_code=400, detail={"message": str(e), **e.counts})
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except LookupError as e:
        raise HTTPException(status_code=409, detail=str(e))
    return r


@app.get("/api/sheets")
def api_sheets(db: Session = Depends(get_db)):
    """最新快照的工作表清單＋各表未結筆數（週報『選工作表』用）。"""
    return query.sheets(db)


@app.get("/api/departments")
def api_departments(request: Request, db: Session = Depends(get_db)):
    if getattr(request.state, "personal_only", False):   # 只給自己弱點所在的部門
        return sorted({f.department for f in query._latest_findings(db) if f.department})
    return query.departments(db)


@app.get("/api/owners")
def api_owners(db: Session = Depends(get_db)):
    """既有負責人清單，供編輯視窗可搜尋下拉(負責人可新增、部門不可)。"""
    return query.owners(db)


@app.get("/api/reconcile")
def api_reconcile(department: str | None = None, db: Session = Depends(get_db)):
    """對帳健檢：跑一組『A 應等於 B』不變式，讓操作者不靠 AI 也能確認數字兜得起來。"""
    return query.reconcile_check(db, department=department)


@app.get("/api/owner-summary")
def api_owner_summary(department: str | None = None, due_max: int | None = None,
                      lead: int = 0, db: Session = Depends(get_db)):
    """負責人角度：誰還有幾隻＋狀態分佈。due_max=只算距到期≤N天；lead=申請提前量(行動期限=到期−lead)。"""
    return query.owner_summary(db, department=department, due_max=due_max, lead=lead)


@app.get("/api/summary")
def api_summary(department: str | None = None, lead: int = 0, db: Session = Depends(get_db)):
    return query.summary(db, department=department, lead=lead)


@app.get("/api/findings")
def api_findings(
    department: str | None = None,
    status: str = "未結案",
    owner: str | None = None,
    severity: str | None = None,
    band: str | None = None,
    keyword: str | None = None,
    sheet_key: str | None = None,
    stage: str | None = None,
    should_apply: bool = False,
    applied: bool = False,
    apply_intent: bool = False,
    progress: str | None = None,
    submitted: bool = False,
    no_owner: bool = False,
    no_due: bool = False,
    risk: str | None = None,
    apply_universe: bool = False,
    not_apply: bool = False,
    no_due_bucket: bool = False,
    horizon: int | None = None,
    no_target: bool = False,
    flagged: bool = False,
    reported: bool = False,
    note_no_progress: bool = False,
    due_min: int | None = None,
    due_max: int | None = None,
    lead: int = 0,
    db: Session = Depends(get_db),
):
    return query.find(db, department=department, status=status, owner=owner,
                      severity=severity, band=band, keyword=keyword, sheet_key=sheet_key,
                      stage=stage, only_should_apply=should_apply, applied=applied,
                      apply_intent=apply_intent, progress=progress, submitted=submitted,
                      no_owner=no_owner, no_due=no_due,
                      risk=risk, apply_universe=apply_universe, not_apply=not_apply, no_due_bucket=no_due_bucket, horizon=horizon,
                      no_target=no_target, flagged=flagged, reported=reported, note_no_progress=note_no_progress,
                      due_min=due_min, due_max=due_max, lead=lead)


# ── 查同部門落點（W23，U5：同事互相幫查）──
# 只回下面這幾欄（白名單）：描述／Plugin Output／Solution／See Also／備註／附件一律不在這裡；沒有匯出。
_DEPT_QUERY_FIELDS = ("name", "severity", "department", "owner", "effective_due", "progress")


@app.get("/api/dept-query")
def api_dept_query(request: Request, q: str = "", db: Session = Depends(get_db),
                   user: User = Depends(require_real_user)):
    """自己部門（含別人名下）的弱點落點。一定要先給查詢條件（至少 2 個字，同名錄搜尋）；每次查詢留紀錄。"""
    terms = names.collapse(q).lower().split()
    if len("".join(terms)) < 2:
        raise HTTPException(status_code=400, detail="請先輸入查詢條件（IP、弱點名稱、負責人…至少 2 個字）")
    dept = (user.department or "").strip()
    if not dept:
        raise HTTPException(status_code=403, detail="你的帳號沒有部門，請管理員設定後再查")
    tok = query.VIEW_SCOPE.set(access.Scope(depts=frozenset([dept])))
    try:
        rows = query.find(db, department=dept, status="全部")
    finally:
        query.VIEW_SCOPE.reset(tok)
    hit = [r for r in rows if all(t in " ".join(str(r.get(k) or "").lower()
                                               for k in ("host", "name", "owner", "plugin_id")) for t in terms)]
    found = {f.id: f for f in db.execute(select(Finding).where(Finding.id.in_([r["id"] for r in hit]))).scalars()}
    out = []
    for r in hit:
        f = found[r["id"]]
        port = query.raw_port(f.raw)
        out.append(dict({k: r.get(k) for k in _DEPT_QUERY_FIELDS}, host=f.host if (port and f.host) else r.get("host"),
                        port=port, close_status=r.get("eff_close_status")))
    _audit_after_commit(db, swallow_all=True, username=user.username, action="dept_query",
                        target=f"count:{len(out)}", detail="q=%s dept=%s" % (q[:100], dept), ip=_client_ip(request))
    return {"department": dept, "count": len(out), "items": out}


@app.get("/api/ranking")
def api_ranking(by: str = "owner", department: str | None = None, db: Session = Depends(get_db)):
    """負責人/部門排行榜（依逾期多寡）。by=owner|department。"""
    if by == "department":
        return query.ranking_by_department(db)
    return query.ranking_by_owner(db, department=department)


@app.get("/api/sla")
def api_sla(department: str | None = None, db: Session = Depends(get_db)):
    return query.sla(db, department=department)


@app.get("/api/close-stats")
def api_close_stats(department: str | None = None, db: Session = Depends(get_db)):
    """結案統計：本期新結案(快照 delta)＋依結案人。來源 Excel 確認為準。"""
    return query.close_stats(db, department=department)


@app.get("/api/trend")
def api_trend(department: str | None = None, limit: int = 12, db: Session = Depends(get_db)):
    """未結趨勢：每次匯入當下的未結數／逾期數（供主管週報折線）。"""
    return query.trend(db, department=department, limit=limit)


@app.get("/api/snapshot")
def api_snapshot(full: bool = False, db: Session = Depends(get_db)):
    """最新快照原封內容（各表欄序＋raw 列），供前端重建 workbook 餵回原本 render。
    預設輕量版（不含長文字欄，見 query.HEAVY_AVG_CHARS）且走伺服器端快取；?full=1 取完整版。"""
    return Response(content=query.snapshot_bytes(db, light=not full), media_type="application/json")


# ── 與上次匯入比較（變化紀錄，見 changes.py） ──
@app.get("/api/batches")
def api_batches(db: Session = Depends(get_db)):
    """所有匯入批次（新→舊）：比較時選「跟哪一次比」、刪錯檔用。"""
    return changes.batches_info(db)


@app.get("/api/compare")
def api_compare(prev: int | None = None, department: str | None = None, db: Session = Depends(get_db)):
    """主管看的數字：上次／本次／差額＋本期變動＋對帳等式。prev 不給＝跟前一批比。"""
    return changes.compare(db, prev_id=prev, department=department)


@app.get("/api/compare/rows")
def api_compare_rows(prev: int | None = None, department: str | None = None, metric: str | None = None,
                     side: str = "cur", event: str | None = None, status: str | None = None,
                     db: Session = Depends(get_db)):
    """點比較表的數字看清單（欄位跟 /api/findings 一樣，多 change_note＝變了什麼）。"""
    return changes.compare_rows(db, prev_id=prev, department=department, metric=metric, side=side, event=event)


@app.get("/api/findings/{finding_id}/history")
def api_finding_history(finding_id: int, db: Session = Depends(get_db),
                        user: User = Depends(require_view)):
    """一筆弱點的歷程（匯入變化＋系統操作，依時間）。沒有這筆權限的人看不到附件的檔名與大小。"""
    f = db.get(Finding, finding_id)
    if f is None:
        raise HTTPException(status_code=404, detail="弱點不存在")
    rows = _latest_rows(db).get(cases.key_str(f))
    _require_read(user, rows, db)
    return changes.history(db, finding_id, show_files=_can_read(user, rows, db), actor=_actor_namer(db, user))


# 【目前沒有接線】W23 的規則：一般使用者看同部門別人名下只能走「查同部門落點」（固定欄位），原始資料端點一律 403。
# 之後若要開放遮罩版原始列，用這份欄位清單（角色設計建議「一般使用者看同部門別人名下」）。
# 用「可給的欄名」而不是「要遮的欄名」：掃描報告換欄名、多出新欄時預設不給。比對前去空白、不分大小寫。
_RAW_PEER_COLS = {
    "host", "內部hostip", "標的ip", "ip", "網址", "資產名稱", "主機", "port", "destinationport",
    "name", "風險項目", "發現", "標的", "auditname", "外部情資", "弱點名稱", "pluginid",
    "發現嚴重性", "findingseverity", "riskseverity", "severity", "風險等級", "grade", "風險", "risk", "嚴重度",
    "負責單位", "部門", "負責人", "負責人員",
    "修補期限", "改善期限", "預計完成日期", "改善完成日", "首次展延上限", "首次展延期限", "例外核准期限",
    "預計完成日", "修補完成日", "結案狀態", "改善狀況", "結案日期",
}


def _raw_peer_cols(cols: list) -> list:
    """同部門別人名下可給的欄（目前沒有呼叫端）。"""
    return [c for c in cols if "".join(str(c).split()).lower() in _RAW_PEER_COLS]


@app.get("/api/findings/{finding_id}/raw")
def api_finding_raw(finding_id: int, db: Session = Depends(get_db), user: User = Depends(require_view)):
    """清單點一列看 Excel 原始整列。可讀範圍同歷程／附件（W23 的 _can_read：本人、部門窗口／主管、全公司唯讀、管理員）；其他 403。"""
    f = db.get(Finding, finding_id)
    if f is None:
        raise HTTPException(status_code=404, detail="弱點不存在")
    b = query.latest_batch(db)
    if b is None or f.batch_id != b.id:
        raise HTTPException(status_code=409, detail="資料已換批，請重新整理頁面")
    if not _can_read(user, _latest_rows(db).get(cases.key_str(f)), db):
        raise HTTPException(status_code=403, detail="權限不足：只能看你看得到範圍內弱點的原始資料")
    raw = f.raw or {}
    sc = db.execute(select(SheetColumns).where(SheetColumns.batch_id == b.id,
                                               SheetColumns.sheet_key == f.sheet_key)).scalars().first()
    cols = [c for c in (sc.columns if sc else []) if c in raw]
    cols += [c for c in raw if c not in set(cols)]
    cols = [c for c in cols if str(c).strip() or raw[c] not in (None, "")]   # 沒欄名的空白欄不列
    return {"id": f.id, "host": query.display_host(f), "name": f.name, "plugin_id": f.plugin_id,
            "fields": [[c, raw[c]] for c in cols], "masked": []}


def _backup_stalled(db: Session, where: str, e: BackupStalled) -> HTTPException:
    """動資料前的備份卡住：這次不做、記告警並通知（通知在背景，寄不出不影響這個回應）。"""
    db.rollback()
    logging.getLogger(__name__).warning("%s：%s，沒有動資料", where, e)
    backupalert.report(db.get_bind(), where, e.seconds)
    return HTTPException(status_code=503, detail="%s，這次沒有動資料，請稍後再試" % e)


@app.delete("/api/batches/{batch_id}")
def api_delete_batch(batch_id: int, request: Request, db: Session = Depends(get_db),
                     user: User = Depends(require_super)):
    """刪一批匯入（匯錯檔用）：先備份 DB，再刪這批與它造成的變化紀錄；刪的是最新批就退回前一批。"""
    db_path = config.DB_URL[len("sqlite:///"):] if config.DB_URL.startswith("sqlite:///") else None
    backup = None
    if db_path and Path(db_path).exists():
        backup = f"{db_path}.bak-before-delete-batch{batch_id}-{dt.datetime.now().strftime('%Y%m%d_%H%M%S')}"
        try:
            backup_sqlite(db_path, backup, stall_seconds=appsettings.backup_stall_seconds(db))
        except BackupStalled as e:
            raise _backup_stalled(db, "delete_batch", e)
    uname = user.username   # delete_batch 會結束目前交易，之後不靠 ORM 物件
    try:
        r = changes.delete_batch(db, batch_id)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except OperationalError:
        db.rollback()
        logging.getLogger(__name__).exception("刪批寫入失敗")
        kept = "（刪批前的備份 %s 已留著）" % Path(backup).name if backup else ""
        raise HTTPException(status_code=503, detail="資料庫忙碌，請稍後再試；這次沒有刪除任何資料" + kept)
    r["db_backup"] = backup
    r["audit_pending"] = _audit_after_commit(db, username=uname, action="delete_batch", target=f"batch:{batch_id}",
                       detail=f"{r.get('source_file') or ''} {r.get('rows')}筆；備份 {backup}", ip=_client_ip(request))
    import threading
    threading.Thread(target=query.warm_snapshot_cache, daemon=True).start()
    return r


@app.get("/api/snapshot-meta")
def api_snapshot_meta(request: Request, db: Session = Depends(get_db)):
    """輕量：最新批次識別（匯入時間/檔名/列數），供前端快取判斷『資料換了沒』，免下載整包 snapshot。"""
    b = query.latest_batch(db)
    if not b:
        return {"batch_id": None, "imported_at": None, "source_file": None, "row_count": 0,
                "rules_version": logic.RULES_VERSION, "batch_rules_version": None}
    dd = importcheck.data_date(b.source_file)
    rows = b.row_count
    if getattr(request.state, "personal_only", False):   # 不給全公司筆數
        rows = len(query._latest_findings(db))
    return {"batch_id": b.id,
            "imported_at": b.imported_at.isoformat() if b.imported_at else None,
            "source_file": b.source_file, "row_count": rows,
            "data_date": dd.isoformat() if dd else None,
            # 規則版本（V2.110）：兩個不同＝最新一批是舊規則算的，管理者開頁時前端會就地重算
            "rules_version": logic.RULES_VERSION, "batch_rules_version": b.rules_version,
            "ov_sig": query.override_sig(db),   # 換了負責人／部門→瀏覽器快取也要重抓
            # 看得到的範圍：換人登入同一台瀏覽器時，不能吃到別人範圍的快取（W23）
            "scope_sig": "" if query.VIEW_SCOPE.get() is None else query.VIEW_SCOPE.get().key}


@app.get("/api/matrix")
def api_matrix(department: str | None = None, db: Session = Depends(get_db)):
    """交叉分析：嚴重度 × 到期時間帶（未結案）。"""
    return query.matrix(db, department=department)


@app.get("/api/stage-stats")
def api_stage_stats(department: str | None = None, db: Session = Depends(get_db)):
    """例外／展延階段統計（未結案）。"""
    return query.stage_stats(db, department=department)


@app.get("/api/report")
def api_report(department: str | None = None, owner: str | None = None,
               db: Session = Depends(get_db)):
    """主管週報：應申請未申請／已申請／預計完成彙總／落後。可依部門或負責人篩選。"""
    return query.weekly_report(db, department=department, owner=owner)


@app.get("/api/cases")
def api_cases(status: str | None = None, department: str | None = None,
              orphan: bool | None = None, suspect: bool | None = None,
              db: Session = Depends(get_db)):
    """承辦案件清單（申請管線）。可篩 status/department/orphan/suspect。"""
    return cases.list_cases(db, status=status, department=department,
                            orphan=orphan, suspect=suspect)


# ── 承辦狀態備份／還原（Super Admin）：把一台的處理進度/預計完成日/備註帶到另一台 ──
@app.get("/api/cases/backup")
def api_cases_backup(request: Request, db: Session = Depends(get_db), user: User = Depends(require_super)):
    from . import casebackup
    data = casebackup.export(db)
    security.log_audit(db, username=getattr(user, "username", None), action="case_backup",
                       target="case", detail=f"items={data['count']}", ip=_client_ip(request))
    db.commit()
    name = "承辦狀態備份_" + dt.datetime.now().strftime("%Y%m%d_%H%M") + ".json"
    return Response(content=json.dumps(data, ensure_ascii=False, indent=1), media_type="application/json",
                    headers={"Content-Disposition": "attachment; filename*=UTF-8''" + quote(name)})


class CaseRestoreIn(BaseModel):
    data: dict
    overwrite: bool = False   # 跟現有資料衝突時是否覆蓋（預設保留現有）
    apply: bool = False       # False＝只預覽


@app.post("/api/cases/restore")
def api_cases_restore(body: CaseRestoreIn, request: Request, db: Session = Depends(get_db),
                      user: User = Depends(require_super)):
    from . import casebackup
    db_path = config.DB_URL[len("sqlite:///"):] if config.DB_URL.startswith("sqlite:///") else None
    uname = getattr(user, "username", None)   # 套用時會結束目前交易，之後不靠 ORM 物件
    try:
        rep = casebackup.restore(db, body.data, overwrite=body.overwrite, apply=body.apply, db_path=db_path)
    except BackupStalled as e:
        raise _backup_stalled(db, "case_restore", e)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    if rep["applied"]:
        _audit_after_commit(db, username=uname, action="case_restore", target="case",
                           detail=f"new={rep['new']} overwritten={rep['overwritten']} skipped={rep['skipped_conflict']} "
                                  f"unmatched={rep['unmatched']} backup={rep['db_backup']}", ip=_client_ip(request))
        db.commit()
    return rep


@app.post("/api/cases/purge-orphans")
def api_purge_orphans(request: Request, db: Session = Depends(get_db),
                      user: User = Depends(require_super)):
    """清除『已消失』(orphan) 案件：來源已無此弱點的舊案件紀錄。需寫入權限，留稽核。"""
    uname = user.username   # purge_orphans 會結束目前交易，之後不靠 ORM 物件
    n = cases.purge_orphans(db)
    _audit_after_commit(db, username=uname, action="purge_orphans",
                       target="case", detail=f"deleted={n}", ip=_client_ip(request))
    return {"deleted": n}


class OverlayIn(BaseModel):
    owner: str | None = None   # 有給才改；空字串＝清除
    department: str | None = None  # 部門(負責人可能是別單位)；空字串＝清除
    note: str | None = None    # 管理追蹤備註
    target_date: str | None = None  # 預計完成日(ISO yyyy-mm-dd)；空字串＝清除
    progress: str | None = None  # 處理進度(處理中/等複掃)；空字串＝清除
    # 資安已確認結案的證據（progress＝資安已確認結案 時必填；2026-10-28）
    confirm_by: str | None = None
    confirm_date: str | None = None
    confirm_basis: str | None = None
    owner_pick: str | None = None   # 從名錄挑的那一筆（員編或 g:<群組 id>；同名多人時必填，V2.113）
    set_owner: bool = False     # 是否要改負責人
    set_department: bool = False  # 是否要改部門
    set_note: bool = False      # 是否要改追蹤備註
    set_target: bool = False    # 是否要改預計完成日
    set_progress: bool = False  # 是否要改處理進度
    rescan_sent: bool | None = None   # 已送複掃（W15）；沒帶＝不動


def _latest_rows(db: Session) -> dict:
    """最新一批：弱點身分（cases.key_str）→ 同身分的各列。批次每個請求只建一次。"""
    b = query.latest_batch(db)
    out: dict = {}
    if b:
        for f in db.execute(select(Finding).where(Finding.batch_id == b.id).order_by(Finding.id)).scalars().all():
            out.setdefault(cases.key_str(f), []).append(f)
    return out


def _overlay_fields(body) -> dict:
    fields = {}
    if body.set_owner:
        fields["owner"] = body.owner
    if body.set_department:
        fields["department"] = body.department
    if body.set_note:
        fields["note"] = body.note
    if body.set_target:
        fields["target_date"] = body.target_date
    if body.set_progress:
        fields["progress"] = body.progress
        fields.update(_confirm_fields(body))
    if getattr(body, "rescan_sent", None) is not None:   # 批次端點沒有這欄
        fields["rescan_sent"] = body.rescan_sent
    return fields


@app.post("/api/findings/{finding_id}/overlay")
def api_set_overlay(finding_id: int, body: OverlayIn, request: Request,
                    db: Session = Depends(get_db), user: User = Depends(require_write_role)):
    """管理員在系統內改一筆弱點的可寫欄位（負責人／追蹤備註／預計完成日／處理進度）：存疊加層、重匯不洗掉、不動 Excel。
    疊加層＋只收信帳號＋稽核同一個交易（V2.113）。"""
    _f = db.get(Finding, finding_id)
    if _f is None:
        raise HTTPException(status_code=404, detail="弱點不存在")
    key = cases.key_str(_f)
    rows = _latest_rows(db).get(key)
    not_latest = HTTPException(status_code=400, detail="這筆弱點不在最新一批資料裡，不能修改")
    if not rows:
        raise not_latest
    _require_key(user, rows, db)   # super 全部／dept_admin 限自己部門／user 限自己的（同身分每一列都要過）
    fields = _overlay_fields(body)
    if not fields:
        raise HTTPException(status_code=400, detail="沒有要改的欄位")
    db.rollback()   # 結束查詢用的交易
    with _one_write(db):
        rows = _locked_rows(db, key)
        if not rows:
            raise not_latest
        _require_key(user, rows, db)
        tgt = rows[0]
        if not _may_reassign(db, user) and _reassigns(db, user, body, tgt):
            raise HTTPException(status_code=403, detail=_REASSIGN_DENIED)
        chk = None
        if body.set_owner:   # 名錄啟用後：負責人須從名錄選（不變／清除放行；V2.113）
            chk = directory.check_owner(db, body.owner, tgt.owner, body.owner_pick)
            if not chk["ok"]:
                raise HTTPException(status_code=400, detail=chk["error"])
        if body.set_department:
            err = directory.check_department(db, body.department, tgt.department)
            if err:
                raise HTTPException(status_code=400, detail=err)
        err = transfers.cross_department_error(db, rows, fields, chk)   # 換部門一律走轉單（W26）
        if err:
            raise HTTPException(status_code=400, detail=err)
        person = _picked_person(chk)
        r = cases.set_overlay(db, tgt.id, fields, commit=False, rows_by_key={key: rows}, person=person)
        if chk and chk.get("person") is not None and not chk.get("identity_only"):
            r["owner_link"] = directory.link_account(db, chk["person"], getattr(user, "username", None))
        security.log_audit(db, username=user.username, action="set_overlay",   # log_audit 的 commit＝整筆一起進
                           target=f"vuln:{r['vuln_key']}", detail=str({k: v for k, v in r.items() if (k in fields or k.startswith("confirm_"))
                                       and not (k == "progress" and r.get("progress_changed") is False)}),
                           ip=_client_ip(request))
    return r


def _confirm_fields(body) -> dict:
    """有帶的證據欄才傳（沒帶＝沿用原本的，只限原本就是資安已確認結案）。"""
    return {k: getattr(body, k) for k in ("confirm_by", "confirm_date", "confirm_basis") if getattr(body, k) is not None}


class BulkOverlayIn(BaseModel):
    ids: list[int]
    owner: str | None = None
    department: str | None = None
    note: str | None = None
    target_date: str | None = None
    progress: str | None = None
    # 資安已確認結案的證據：批次一次套同一份（2026-10-28）
    confirm_by: str | None = None
    confirm_date: str | None = None
    confirm_basis: str | None = None
    owner_pick: str | None = None
    set_owner: bool = False
    set_department: bool = False
    set_note: bool = False
    set_target: bool = False
    set_progress: bool = False
    note_mode: str = "append"               # append＝接在舊備註後面（預設）／replace＝取代
    expect: dict[str, str] | None = None    # 預檢回傳的指紋；有帶就比對，預檢後被改過整批不套用


def _bulk_plan(db: Session, user, body: BulkOverlayIn) -> dict:
    """預檢與套用共用：欄位檢查、上限、逐筆分類（可改／沒權限／不存在／欄位不合格）。"""
    fields = _overlay_fields(body)
    if not fields:
        raise HTTPException(status_code=400, detail="沒有要改的欄位")
    if body.note_mode not in ("append", "replace"):
        raise HTTPException(status_code=400, detail="追蹤備註的寫法只能是「接在後面」或「取代」")
    if not body.ids:
        raise HTTPException(status_code=400, detail="未選取任何弱點")
    if len(body.ids) > batchedit.MAX_ITEMS:
        raise HTTPException(status_code=400, detail=batchedit.too_many_message(len(body.ids)))
    chk = directory.check_owner(db, body.owner, None, body.owner_pick) if body.set_owner else None
    derr = directory.check_department(db, body.department, None) if body.set_department else None
    rows_by_key = _latest_rows(db)
    ok, skipped, failed = [], [], []
    seen: set = set()
    may_reassign = _may_reassign(db, user)
    for fid in body.ids:
        f = db.get(Finding, fid)
        if f is None:
            failed.append({"id": fid, "error": "不存在"}); continue
        k = cases.key_str(f)
        if k in seen:
            continue
        seen.add(k)
        tgt = rows_by_key[k][0] if k in rows_by_key else None
        if tgt is None:
            failed.append({"id": fid, "error": "不在最新一批資料裡"}); continue
        if not _rows_scope_ok(user, rows_by_key[k], db):
            skipped.append({"id": fid, "error": "無權限"}); continue
        if not may_reassign and _reassigns(db, user, body, tgt):
            skipped.append({"id": fid, "error": _REASSIGN_DENIED}); continue
        if chk is not None and not chk["ok"] and not directory.check_owner(db, body.owner, tgt.owner, body.owner_pick)["ok"]:
            failed.append({"id": fid, "error": chk["error"]}); continue
        if derr and directory.check_department(db, body.department, tgt.department):
            failed.append({"id": fid, "error": derr}); continue
        mine = None if chk is None else directory.check_owner(db, body.owner, tgt.owner, body.owner_pick)
        cross = transfers.cross_department_error(db, rows_by_key[k], fields, mine)
        if cross:
            failed.append({"id": fid, "error": cross}); continue
        ok.append((fid, tgt))
    return {"fields": fields, "chk": chk, "ok": ok, "skipped": skipped, "failed": failed, "unique": len(seen),
            "rows_by_key": rows_by_key}


@app.post("/api/findings/bulk-overlay/preview")
def api_bulk_preview(body: BulkOverlayIn, db: Session = Depends(get_db),
                     user: User = Depends(require_write_role)):
    """套用前預檢：照套用的規則算出「原值 → 新值」，全程只讀不寫（不鎖住別人存檔）。"""
    plan = _bulk_plan(db, user, body)
    items, expect, hosts = [], {}, set()
    skipped, failed = plan["skipped"], plan["failed"]
    will_change = unchanged = 0
    from .models import Case
    case_of = {c.vuln_key: c for c in db.execute(select(Case)).scalars().all()}
    for fid, tgt in plan["ok"]:
        before = batchedit.state(db, tgt, case_of.get(cases.key_str(tgt)))
        expect[str(fid)] = batchedit.sig(before)
        host, name = query.display_host(tgt), tgt.name or tgt.plugin_id
        fields = batchedit.item_fields(plan["fields"], before, body.note_mode)
        try:
            mine_chk = directory.check_owner(db, body.owner, tgt.owner, body.owner_pick) if body.set_owner else None
            after = batchedit.simulate(db, tgt, before, fields, _picked_person(mine_chk)) if fields else before
        except ValueError as e:
            failed.append({"id": fid, "error": str(e)}); continue
        differs = batchedit.sig(before) != batchedit.sig(after)
        will_change += differs
        unchanged += not differs
        hosts.update(batchedit.host_names(host))
        items.append({"id": fid, "host": host, "name": name, "changes": batchedit.changes_between(before, after, _is_super(user))})
    summary: dict = {}
    for it in items:
        for c in it["changes"]:
            key = (c["label"], c["old"], c["new"])
            summary[key] = summary.get(key, 0) + 1
    return {"requested": len(body.ids), "unique": plan["unique"], "hosts": len(hosts),
            "will_change": will_change, "unchanged": unchanged,
            "no_permission": len(skipped), "missing": sum(1 for x in failed if x["error"] in ("不存在", "不在最新一批資料裡")),
            "skipped": skipped, "failed": failed, "items": items, "expect": expect,
            "summary": [{"label": k[0], "old": k[1], "new": k[2], "count": n} for k, n in summary.items()]}


def _run_bulk(db: Session, user, todo: list, rows_by_key: dict, summary: str, note_mode: str,
              check_expect: bool, ip, progress: Optional[dict] = None) -> dict:
    """批次寫入迴圈（批次修改 W24 與表格匯入 W25 共用）：一筆一個交易（疊加層＋稽核＋復原用紀錄）。
    呼叫前要先結束讀取交易（db.rollback）。todo 每筆：fid／tgt／key／tgt_id／batch_id／fields／chk／owner／pick／expect。"""
    uname = getattr(user, "username", None)
    failed: list = []
    done_ids: list = []
    changed, unchanged = 0, 0
    link = ""
    linked_ids: set = set()
    rec = None   # 有東西真的改到才建批次號
    rec_no = None    # 已經 commit 進資料庫的批次號
    stopped = 0      # 資料庫忙碌而沒處理到的筆數
    hosts: set = set()
    for done, t in enumerate(todo):
        batchedit.yield_to_others(done)
        fid, tgt, key, fields, chk = t["fid"], t["tgt"], t["key"], t["fields"], t["chk"]
        try:
            # 一筆一個交易：拿寫入鎖 → 重讀 → 再比一次指紋 → 寫 → commit
            batchedit.lock_for_write(db)
            rows = rows_by_key[key]
            if batchedit.latest_batch_id(db) != t["batch_id"]:
                db.rollback()
                failed.append({"id": fid, "error": "套用途中資料換了一批，這筆沒有寫入"})
                continue
            actor = _actor_now(db, user)
            if actor is None:   # 帳號或名錄途中停用：這筆跟剩下的都不寫
                db.rollback()
                failed += [{"id": x["fid"], "error": _NOT_WRITTEN_DENIED} for x in todo[done:]]
                break
            for f in rows:
                db.refresh(f)
            if not _rows_scope_ok(actor, rows, db):
                db.rollback()
                failed.append({"id": fid, "error": _NOT_WRITTEN_DENIED})
                continue
            if ("owner" in fields or "department" in fields) and not _may_reassign(db, actor) and _reassigns(
                    db, actor, SimpleNamespace(set_owner="owner" in fields, owner=fields.get("owner"),
                                               owner_pick=t["pick"], set_department="department" in fields,
                                               department=fields.get("department")), tgt):
                db.rollback()   # 途中被收回改派權：自己名下的仍可改別的欄位，換人／換部門不行
                failed.append({"id": fid, "error": _REASSIGN_DENIED})
                continue
            mine_chk = None if chk is None else directory.check_owner(db, t["owner"], tgt.owner, t["pick"])
            cross = transfers.cross_department_error(db, rows, fields, mine_chk)
            if cross:
                db.rollback()
                failed.append({"id": fid, "error": cross})
                continue
            host = query.display_host(tgt)
            before = batchedit.state(db, tgt)
            if check_expect and t["expect"] != batchedit.sig(before):
                db.rollback()
                failed.append({"id": fid, "host": host, "error": "套用途中被別人改過，這筆沒有寫入"})
                continue
            mine = batchedit.item_fields(fields, before, note_mode)
            person = _picked_person(mine_chk)   # 指定的是名錄上哪一位（W18）
            r1 = cases.set_overlay(db, t["tgt_id"], mine, commit=False, rows_by_key=rows_by_key, person=person) if mine else None
            linked, person_id = "", None
            if chk and chk.get("person") is not None and not chk.get("identity_only") and chk["person"].id not in linked_ids:
                person_id = chk["person"].id
                linked = directory.link_account(db, chk["person"], uname)
            db.flush()
            after = batchedit.state(db, tgt)
            differs = batchedit.sig(after) != batchedit.sig(before)
            if differs:
                if rec is None:
                    rec = batchedit.new_batch(db, uname, "overlay", summary)
                batchedit.add_item(db, rec, tgt, before, after)
            no = rec.id if rec is not None else None
            log = None
            if r1 is not None:
                log = {k2: v for k2, v in r1.items() if (k2 in mine or k2.startswith("confirm_"))
                       and not (k2 == "progress" and r1.get("progress_changed") is False)}
                if differs:
                    log["batch_no"] = no   # 整批復原時，申請統計靠這個號把原變更與復原一起略過
            if log is None:
                db.commit()
            else:
                security.log_audit(db, username=uname, action="set_overlay", target=f"vuln:{r1['vuln_key']}",
                                   detail=str(log), ip=ip)
            # commit 成功才算數
            batchedit.note_commit(progress, fid, differs, batch_no=no)
            changed += differs
            unchanged += not differs
            rec_no = no
            link = link or linked
            linked_ids.add(person_id)
            done_ids.append(fid)
            hosts.update(batchedit.host_names(host))
        except ValueError as e:
            db.rollback()   # 失敗的這筆什麼都不留（2026-10-19）
            if rec_no is None:
                rec = None
            failed.append({"id": fid, "error": str(e)})
        except OperationalError:
            db.rollback()
            logging.getLogger(__name__).exception("批次套用中途停止")
            stopped = len(todo) - done
            failed += [{"id": x["fid"], "error": "資料庫忙碌，沒有寫入"} for x in todo[done:]]
            break
    return {"changed": changed, "unchanged": unchanged, "batch_no": rec_no, "stopped": stopped, "link": link,
            "hosts": hosts, "failed": failed, "done_ids": done_ids}


@app.post("/api/findings/bulk-overlay")
def api_bulk_overlay(body: BulkOverlayIn, request: Request, db: Session = Depends(get_db),
                     user: User = Depends(require_write_role)):
    """批次改多筆弱點的疊加欄（負責人／部門／備註／預計完成日／處理進度）：一次套同一個值（備註可附加）。
    權限看最新一批的同身分那一列；逐筆一個交易（疊加層＋稽核＋復原用紀錄）；無權限只回 id、不回主機。
    回 requested（送來幾筆）／unique（去重後的弱點數）／changed／unchanged／failed／batch_no（批次號）。"""
    plan = _bulk_plan(db, user, body)
    fields, chk, skipped, failed = plan["fields"], plan["chk"], plan["skipped"], plan["failed"]
    uname = getattr(user, "username", None)
    rows_by_key = plan["rows_by_key"]
    if body.expect is not None:
        # 預檢看過的每一筆，現在都要還能改、而且內容沒變（被轉走、消失、沒權限也算變了）
        now_ok = {str(fid): tgt for fid, tgt in plan["ok"]}
        stale = []
        for key in dict.fromkeys(list(body.expect) + list(now_ok)):
            tgt = now_ok.get(key)
            if tgt is None or body.expect.get(key) != batchedit.sig(batchedit.state(db, tgt)):
                # 只有通過權限的列才講主機名；其餘（沒權限、消失、亂填的編號）只回編號
                stale.append((query.display_host(tgt) if tgt is not None else None) or "#%s" % key[:12])
        if stale:
            raise HTTPException(status_code=409, detail="預檢之後有 %d 筆資料被改過、移走或沒有權限了（%s），這次一筆都沒有套用；請重新預檢再看一次" % (
                len(stale), "、".join(stale[:10]) + (" 等" if len(stale) > 10 else "")))
    summary = "、".join(batchedit.FIELD_LABEL[k] for k in batchedit.FIELD_LABEL if k in fields)
    if "note" in fields:
        summary += "（備註%s）" % ("取代" if body.note_mode == "replace" else "接在後面")
    # 迴圈要用的全部先轉成純值，再結束查詢用的交易：鎖之前不碰 ORM 屬性
    todo = [{"fid": fid, "tgt": tgt, "key": cases.key_str(tgt), "tgt_id": tgt.id, "batch_id": tgt.batch_id,
             "fields": fields, "chk": chk, "owner": body.owner, "pick": body.owner_pick,
             "expect": None if body.expect is None else body.expect.get(str(fid))} for fid, tgt in plan["ok"]]
    ip = _client_ip(request)
    db.rollback()
    run = _run_bulk(db, user, todo, rows_by_key, summary, body.note_mode, body.expect is not None, ip)
    failed += run["failed"]
    changed, unchanged, rec_no, stopped = run["changed"], run["unchanged"], run["batch_no"], run["stopped"]
    link, hosts = run["link"], run["hosts"]
    applied = changed + unchanged
    detail = "fields=%s requested=%d unique=%d changed=%d unchanged=%d skipped=%d failed=%d batch=%s" % (
        list(fields.keys()), len(body.ids), plan["unique"], changed, unchanged, len(skipped), len(failed),
        rec_no if rec_no is not None else "-")
    message = ""
    if stopped:
        detail += " partial=%d" % stopped
        message = ("部分套用：已寫入 %d 筆（批次號 %d，可到「批次修改紀錄」整批復原），其餘 %d 筆沒有寫入" % (changed, rec_no, stopped)
                   if rec_no is not None else "資料庫忙碌，%d 筆沒有寫入，請稍後再試" % stopped)
    # 總稽核寫不進去也要把結果（寫了幾筆、批次號）回給使用者
    _audit_after_commit(db, swallow_all=True, username=uname, action="bulk_overlay", target=f"count:{applied}",
                        detail=detail, ip=_client_ip(request))
    return {"requested": len(body.ids), "unique": plan["unique"], "changed": changed, "unchanged": unchanged,
            "applied": applied, "skipped": skipped, "failed": failed, "total": len(body.ids), "owner_link": link,
            "hosts": len(hosts), "batch_no": rec_no, "partial": bool(stopped), "message": message}


# ── 批次修改紀錄與整批復原（W24）──
def _actor_namer(db: Session, user) -> actors.Namer:
    """「誰做的」欄位（W30）：最高管理員／免登入給帳號，其他人只給姓名。"""
    return actors.namer(db, _open_mode(db) or _is_super(user))


def _named(n: actors.Namer, row: dict, *fields: str) -> dict:
    for k in fields:
        if k in row:
            row[k] = n.name(row[k])
    return row


def _see_all_batches(user, db) -> bool:
    return _open_mode(db) or config.canon_role(getattr(user, "role", "")) == config.ROLE_SUPER


def _own_batch(db: Session, user, batch_no: int) -> BatchEdit:
    b = db.get(BatchEdit, batch_no)
    if b is None:
        raise HTTPException(status_code=404, detail="沒有這個批次號")
    uname = getattr(user, "username", None)
    if not (_see_all_batches(user, db) or (uname and b.username == uname)):
        raise HTTPException(status_code=403, detail="只能查看與復原自己做的批次修改")
    return b


@app.get("/api/batch-edits")
def api_batch_edits(db: Session = Depends(get_db), user: User = Depends(require_view)):
    everyone = _see_all_batches(user, db)
    n = _actor_namer(db, user)
    return {"scope": "全部" if everyone else "本人",
            "items": [_named(n, r, "username", "reverted_by")
                      for r in batchedit.list_batches(db, getattr(user, "username", None), everyone)]}


@app.get("/api/batch-edits/{batch_no}")
def api_batch_edit_detail(batch_no: int, request: Request, db: Session = Depends(get_db),
                          user: User = Depends(require_view)):
    d = batchedit.detail(db, _own_batch(db, user, batch_no), _is_super(user))
    if getattr(request.state, "personal_only", False):   # 以前當窗口時改的列可能已是別人的（W80）
        rows = _latest_rows(db)
        for it, out in zip(batchedit.items_of(db, batch_no), d["items"]):
            if not _can_read(user, rows.get(it.vuln_key), db):
                out.update(host=_NOT_MINE, name=_NOT_MINE, changes=[])
    return _named(_actor_namer(db, user), d, "username", "reverted_by")


@app.post("/api/batch-edits/{batch_no}/undo")
def api_batch_edit_undo(batch_no: int, request: Request, db: Session = Depends(get_db),
                        user: User = Depends(require_write_role)):
    personal = getattr(request.state, "personal_only", False)
    b = _own_batch(db, user, batch_no)
    rows = _latest_rows(db)
    uname, owner_name = getattr(user, "username", None), b.username

    def recheck():
        """每筆重看：停用、或不再看得到這個批次（不是本人也不是最高管理員）→ None；否則回現在有沒有改派權。"""
        actor = _actor_now(db, user)
        if actor is None or not (_see_all_batches(actor, db) or (uname and owner_name == uname)):
            return None
        return _may_reassign(db, actor)

    out = batchedit.undo(db, b, uname, rows, lambda f: _scope_ok_now(db, user, f), _client_ip(request),
                         reassign_denied=_REASSIGN_DENIED, recheck=recheck)
    if personal:   # 以前當窗口時改的列可能已是別人的：沒權限的不回主機與弱點名稱（W80）
        for k in out.get("kept", []):
            if k.get("reason") in ("沒有權限", "已不在最新一批資料裡"):
                k["host"] = k["name"] = _NOT_MINE
    return out


# ── 整批轉單（W26）：負責人與部門一起換、轉單紀錄、整批收回。不寄任何信 ──
class TransferIn(BaseModel):
    ids: list[int]
    owner: str | None = None
    owner_pick: str | None = None
    department: str | None = None
    reason: str | None = None
    clear_target: bool = False
    expect: dict[str, str] | None = None      # 預覽回傳的指紋；送出時必帶
    confirm_same_name: bool = False


class TransferResolveIn(BaseModel):
    item_ids: list[int]
    choice: str


def _require_transfer_role(user, db) -> None:
    """管理員全部、部門窗口限自己部門（可轉到別部門）；負責人本人與一般使用者不能轉。"""
    if _open_mode(db) or access.perm_for(db, user).can_send:
        return
    raise HTTPException(status_code=403, detail="轉單限最高管理員或部門窗口")


def _transfer_plan(db: Session, user, body: TransferIn) -> dict:
    _require_transfer_role(user, db)
    if not body.ids:
        raise HTTPException(status_code=400, detail="未選取任何弱點")
    if len(body.ids) > batchedit.MAX_ITEMS:
        raise HTTPException(status_code=400, detail=batchedit.too_many_message(len(body.ids)))
    if not _may_reassign(db, user):
        raise HTTPException(status_code=403, detail=_REASSIGN_DENIED)
    try:
        target = transfers.check_target(db, body.owner, body.department, body.owner_pick, body.reason)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    rows_by_key = _latest_rows(db)
    ok, skipped, failed, seen = [], [], [], set()
    for fid in body.ids:
        f = db.get(Finding, fid)
        if f is None:
            failed.append({"id": fid, "error": "不存在"}); continue
        k = cases.key_str(f)
        if k in seen:
            continue
        seen.add(k)
        if k not in rows_by_key:
            failed.append({"id": fid, "error": "不在最新一批資料裡"}); continue
        if not _rows_scope_ok(user, rows_by_key[k], db):
            skipped.append({"id": fid, "error": "無權限"}); continue
        ok.append((fid, k, rows_by_key[k][0]))
    return {"target": target, "ok": ok, "skipped": skipped, "failed": failed, "unique": len(seen),
            "rows_by_key": rows_by_key}


def _same_person(before: dict, target: dict, f) -> bool:
    emp = (getattr(target["person"], "employee_id", None) or "").strip()
    return (names.collapse(before["owner"]) == target["owner"]
            and names.collapse(before["department"]) == target["department"]
            and (not emp or f.owner_emp == emp))   # 同名不同員編＝換人


@app.post("/api/transfers/preview")
def api_transfer_preview(body: TransferIn, db: Session = Depends(get_db),
                         user: User = Depends(require_write_role)):
    """轉單預覽（只讀）：每筆「原負責人／原部門 → 新負責人／新部門」。"""
    plan = _transfer_plan(db, user, body)
    t = plan["target"]
    items, expect, hosts = [], {}, set()
    unchanged = 0
    for fid, _key, tgt in plan["ok"]:
        before = batchedit.state(db, tgt)
        if _same_person(before, t, tgt):
            unchanged += 1
            continue
        expect[str(fid)] = batchedit.sig(before)
        host = query.display_host(tgt)
        hosts.update(batchedit.host_names(host))
        items.append({"id": fid, "host": host, "name": tgt.name or tgt.plugin_id,
                      "from": transfers.who(before["department"], before["owner"]),
                      "to": transfers.who(t["department"], t["owner"]),
                      "progress": transfers.progress_text(before), "target_date": before["target_date"]})
    return {"requested": len(body.ids), "unique": plan["unique"], "will_change": len(items),
            "unchanged": unchanged, "hosts": len(hosts), "no_permission": len(plan["skipped"]),
            "skipped": plan["skipped"], "failed": plan["failed"], "items": items, "expect": expect,
            "same_name_warning": t["warning"], "notice": transfers.EXCEL_NOTICE,
            "no_mail_notice": transfers.no_mail_notice(db, t)}


@app.post("/api/transfers")
def api_transfer(body: TransferIn, request: Request, db: Session = Depends(get_db),
                 user: User = Depends(require_write_role)):
    if body.expect is None:
        raise HTTPException(status_code=400, detail="請先預覽再送出")
    plan = _transfer_plan(db, user, body)
    target = plan["target"]
    if target["warning"] and not body.confirm_same_name:
        raise HTTPException(status_code=409, detail=target["warning"] + "；確認後才能轉")
    now_ok = {str(fid): (fid, key, tgt) for fid, key, tgt in plan["ok"]}
    stale, todo = [], []
    for k, sig in body.expect.items():
        row = now_ok.get(k)
        if row is None or batchedit.sig(batchedit.state(db, row[2])) != sig:
            stale.append((query.display_host(row[2]) if row else None) or "#%s" % k[:12])
        else:
            todo.append((row[0], row[1]))
    # 預覽後才變成「可以轉」的（原本就一樣、後來被改掉）也算改過
    stale += [query.display_host(tgt) for k, (_f, _k, tgt) in now_ok.items()
              if k not in body.expect and not _same_person(batchedit.state(db, tgt), target, tgt)]
    if stale:
        raise HTTPException(status_code=409, detail="預覽之後有 %d 筆資料被改過、移走或沒有權限了（%s），這次一筆都沒有轉；請重新預覽" % (
            len(stale), "、".join(str(x) for x in stale[:10]) + (" 等" if len(stale) > 10 else "")))
    if not todo:
        raise HTTPException(status_code=400, detail="沒有可以轉的弱點（已經是這位負責人，或沒有權限）")
    r = transfers.apply(db, user, target, todo, plan["rows_by_key"], body.expect, body.clear_target,
                        lambda f: _transfer_ok_now(db, user, f), _client_ip(request))
    r["skipped"] = plan["skipped"]
    r["failed"] = plan["failed"] + r["failed"]
    r["notice"] = transfers.EXCEL_NOTICE
    r["no_mail_notice"] = transfers.no_mail_notice(db, target)
    if r["transfer_no"] is not None:
        _audit_after_commit(db, swallow_all=True, username=getattr(user, "username", None), action="transfer_bulk",
                            target="transfer:%d" % r["transfer_no"], ip=_client_ip(request),
                            detail="轉單第 %d 號：%d 筆 → %s" % (
                                r["transfer_no"], r["changed"],
                                transfers.who(target["department"], target["owner"])))
    return r


@app.get("/api/transfers")
def api_transfers(db: Session = Depends(get_db), user: User = Depends(require_view)):
    everyone = _see_all_batches(user, db)
    return {"scope": "全部" if everyone else "跟我（我部門）有關的",
            "items": transfers.list_transfers(db, user, everyone, _actor_namer(db, user))}


@app.get("/api/transfers/conflicts")
def api_transfer_conflicts(db: Session = Depends(get_db), user: User = Depends(require_view)):
    return {"items": transfers.conflicts(db, user, _see_all_batches(user, db))}


@app.post("/api/transfers/conflicts/resolve")
def api_transfer_resolve(body: TransferResolveIn, request: Request, db: Session = Depends(get_db),
                         user: User = Depends(require_write_role)):
    _require_transfer_role(user, db)
    if len(body.item_ids) > batchedit.MAX_ITEMS:
        raise HTTPException(status_code=400, detail=batchedit.too_many_message(len(body.item_ids)))
    see_all = _see_all_batches(user, db)
    try:
        return transfers.resolve(db, user, body.item_ids, body.choice, _latest_rows(db),
                                 lambda f: _transfer_ok_now(db, user, f), see_all, _client_ip(request))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.get("/api/transfers/{transfer_no}")
def api_transfer_detail(transfer_no: int, db: Session = Depends(get_db), user: User = Depends(require_view)):
    t = db.get(Transfer, transfer_no)
    d = None if t is None else transfers.detail(db, user, _see_all_batches(user, db), t, _open_mode(db),
                                                _actor_namer(db, user))
    if d is None:
        raise HTTPException(status_code=404, detail="沒有這個轉單號，或跟你無關")
    return d


@app.post("/api/transfers/{transfer_no}/undo")
def api_transfer_undo(transfer_no: int, request: Request, db: Session = Depends(get_db),
                      user: User = Depends(require_write_role)):
    """整批收回：轉出人（以帳號判斷）與最高管理員。免登入模式只有已登入的管理員能收回。"""
    t = db.get(Transfer, transfer_no)
    if t is None:
        raise HTTPException(status_code=404, detail="沒有這個轉單號")
    why = transfers.undo_block_reason(user, t, _open_mode(db))
    if why:
        raise HTTPException(status_code=403, detail=why)
    open_mode = _open_mode(db)
    return transfers.undo(db, t, user, _latest_rows(db), _client_ip(request),
                          lambda: _actor_now(db, user), open_mode)


# ── AI 表格匯入（W25）：貼上 → 檢查 → 預覽 → 確認 → 套用。寫入一律走批次修改(W24)與轉單(W26) ──
class TableChoices(BaseModel):
    """預覽畫面上人做的選擇；鍵是表格列號或弱點編號。"""
    progress: dict[str, str] = {}
    owner_pick: dict[str, str] = {}
    ack_count: list[int] = []
    assign: dict[str, int] = {}
    tick: dict[str, bool] = {}
    ack_unknown: bool = False
    ack_todo: bool = False
    ack_old: bool = False
    ack_same_name: bool = False


class TableImportIn(BaseModel):
    text: str
    choices: TableChoices = TableChoices()
    expect: dict[str, str] | None = None      # 預覽回傳的指紋；套用時必帶


def _table_plan(db: Session, user, body: TableImportIn) -> tuple:
    try:
        _require_transfer_role(user, db)
        can_transfer = True
    except HTTPException:
        can_transfer = False
    rows_by_key = _latest_rows(db)
    plan = tableimport.build(db, body.text, body.choices.model_dump(), rows_by_key,
                             lambda rows: _rows_scope_ok(user, rows, db), can_transfer,
                             _is_super(user) and not isinstance(user, _AnonUser),
                             None if _may_reassign(db, user) else _REASSIGN_DENIED, access.user_emp(db, user))
    return plan, rows_by_key


@app.post("/api/table-import/preview")
def api_table_preview(body: TableImportIn, db: Session = Depends(get_db),
                      user: User = Depends(require_write_role)):
    """只讀：檢查表格、算出每筆「原值 → 新值」。"""
    plan, _rows = _table_plan(db, user, body)
    plan.pop("_plan")
    plan.pop("_unfinished")
    n = _actor_namer(db, user)
    for r in plan.get("seen_before", []) + plan.get("old_warnings", []):
        _named(n, r, "by")
    for g in plan.get("groups", []):
        for item in g["items"]:
            _named(n, item, "last_by")
    return plan


@app.post("/api/table-import/apply")
def api_table_apply(body: TableImportIn, request: Request, db: Session = Depends(get_db),
                    user: User = Depends(require_write_role)):
    if body.expect is None:
        raise HTTPException(status_code=400, detail="請先預覽再套用")
    plan, rows_by_key = _table_plan(db, user, body)   # 一律用貼上的原文重算，不信任瀏覽器帶來的值
    if plan["blockers"]:
        raise HTTPException(status_code=400, detail="；".join(plan["blockers"]))
    if plan["expect"] != body.expect:
        raise HTTPException(status_code=409, detail="預覽之後資料被改過、移走或權限變了，這次一筆都沒有套用；請重新預覽再看一次")
    entries = plan["_plan"]
    uname = getattr(user, "username", None)
    ip = _client_ip(request)
    out = {"batch_no": None, "transfer_nos": [], "changed": 0, "failed": [], "hosts": 0, "applied_ids": [],
           "attach_ids": [], "attach_denied": 0,
           "partial": False, "message": "", "notice": "", "no_mail_notice": "；".join(plan["no_mail"]),
           "blocked": tableimport.blocked_rows(plan["groups"])}
    if not entries:
        out["message"] = ("；".join(b["message"] for b in out["blocked"]) + "。這次沒有寫入任何資料"
                          if out["blocked"] else "沒有差異，這次沒有寫入任何資料")
        return out
    row_nos = sorted({e["row"] for e in entries})
    summary = "貼上申請表（%d 組）" % len(row_nos)
    normal, moves, part_of = [], {}, {}
    for e in entries:
        tgt = rows_by_key[e["key"]][0]
        if e["transfer"]:
            moves.setdefault((e["owner"], e["department"], e["reason"], e["pick"]), []).append((e["fid"], e["key"]))
            part_of[e["fid"]] = e["part"]
            continue
        person = db.get(DirectoryEntry, e["person_id"]) if e["person_id"] and "owner" in e["fields"] else None
        chk = {"ok": True, "person": person} if "owner" in e["fields"] else None
        normal.append({"fid": e["fid"], "tgt": tgt, "key": e["key"], "tgt_id": tgt.id, "batch_id": tgt.batch_id,
                       "fields": e["fields"], "chk": chk, "owner": e["owner"], "pick": e["pick"],
                       "expect": body.expect[str(e["fid"])]})
    targets = []
    try:
        for (owner, dept, reason, pick), todo in moves.items():
            targets.append((transfers.check_target(db, owner, dept, pick, reason), todo))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    batch_of = {k: rows_by_key[k][0].batch_id for k in {e["key"] for e in entries}}
    hosts: set = set()
    acked = tableimport.acked_lines(plan["groups"])   # 寫入前先組好：組不出來就一筆都不寫（W25-F4）
    state = {"no": None}   # 轉單列的進度／日期也記在同一個批次號

    progress: dict = {}   # 每 commit 一筆就記，中途出錯時照這份寫紀錄（W25-F5）

    def write_audit(fingerprints: dict, not_written: int, note: str = "", show_acked: bool = True) -> None:
        text = "%s：寫入 %d 筆、沒寫入 %d 筆%s" % (summary, out["changed"], not_written, note)
        if state["no"]:
            text += "，批次號 %d" % state["no"]
        if out["transfer_nos"]:
            text += "，轉單號 %s" % "、".join(str(x) for x in out["transfer_nos"])
        if acked and show_acked:
            text += "；台數不符已核對（以展開台數為準）：%s" % "；".join(acked)
        _audit_after_commit(db, swallow_all=True, username=uname, action=tableimport.AUDIT_ACTION,
                            target="count:%d" % out["changed"], ip=ip,
                            detail=json.dumps(dict(fingerprints, summary=text), ensure_ascii=False))

    def write_all() -> None:
        nonlocal hosts
        db.rollback()   # 寫入取鎖前先結束讀取交易
        run = _run_bulk(db, user, normal, rows_by_key, summary, "append", True, ip, progress=progress)
        out["batch_no"], out["changed"], out["failed"] = run["batch_no"], run["changed"], run["failed"]
        out["applied_ids"] = run["done_ids"]
        hosts |= run["hosts"]
        stopped = run["stopped"]
        state["no"] = run["batch_no"]

        def part_writer(wdb: Session, fid: int, f0: Finding):
            """轉單的那一筆裡，進度／預計完成日跟轉單寫在同一個交易（一起成功或一起失敗），
            並記成批次修改（要復原：先收回轉單，再整批復原）。回傳 commit 成功後要做的事。"""
            fields = part_of.get(fid)
            if not fields:
                return None
            before = batchedit.state(wdb, f0)
            r1 = cases.set_overlay(wdb, f0.id, fields, commit=False, rows_by_key=rows_by_key)
            wdb.flush()
            after = batchedit.state(wdb, f0)
            if batchedit.sig(after) == batchedit.sig(before):
                return None
            rec = wdb.get(BatchEdit, state["no"]) if state["no"] else batchedit.new_batch(wdb, uname, "overlay", summary)
            batchedit.add_item(wdb, rec, f0, before, after)
            no = rec.id
            log = {k: v for k, v in r1.items() if k in fields}
            log["batch_no"] = no
            wdb.add(AuditLog(username=uname, action="set_overlay", target="vuln:%s" % r1["vuln_key"],
                             detail=str(log), ip=ip))
            wdb.flush()

            def committed():
                state["no"] = no
            return committed

        for target, todo in targets:
            if stopped:
                out["failed"] += [{"id": fid, "error": "資料庫忙碌，沒有轉"} for fid, _k in todo]
                continue
            if any(batchedit.latest_batch_id(db) != batch_of[k] for _f, k in todo):
                db.rollback()
                out["failed"] += [{"id": fid, "error": "套用途中資料換了一批，這筆沒有轉"} for fid, _k in todo]
                continue
            db.rollback()
            r = transfers.apply(db, user, target, todo, rows_by_key, body.expect, False,
                                lambda f: _transfer_ok_now(db, user, f), ip, pre_write=part_writer, batch_of=batch_of,
                                progress=progress)
            bad = {x["id"] for x in r["failed"]}
            ok_ids = [fid for fid, _k in todo if fid not in bad]
            out["failed"] += r["failed"]
            out["changed"] += r["changed"]
            out["applied_ids"] += ok_ids
            stopped = stopped or (len(bad) if r["partial"] else 0)
            if r["transfer_no"] is not None:
                out["transfer_nos"].append(r["transfer_no"])
                out["notice"] = transfers.EXCEL_NOTICE
                hosts |= {h for fid, k in todo if fid not in bad
                          for h in batchedit.host_names(query.display_host(rows_by_key[k][0]))}
                _audit_after_commit(db, swallow_all=True, username=uname, action="transfer_bulk",
                                    target="transfer:%d" % r["transfer_no"], ip=ip,
                                    detail="轉單第 %d 號（貼上申請表）：%d 筆 → %s" % (
                                        r["transfer_no"], r["changed"],
                                        transfers.who(target["department"], target["owner"])))
        out["partial"] = bool(stopped)
        if stopped:
            out["message"] = "部分套用：已寫入 %d 筆，%d 筆沒有寫入；可重新預覽後再套一次" % (out["changed"], len(out["failed"]))

    try:
        write_all()
    except Exception:
        # 寫到一半出錯：已經寫進去的不能沒有紀錄
        db.rollback()
        try:
            done = progress.get("done_ids", [])
            out["changed"] = progress.get("changed", 0)
            state["no"] = state["no"] or progress.get("batch_no")
            out["transfer_nos"] = progress.get("transfer_nos", [])
            write_audit(tableimport.fingerprint_detail(entries, done, plan["_unfinished"], aborted=True), len(entries) - len(done),
                        "（套用中途出錯，請到批次修改紀錄與轉單紀錄核對）", show_acked=bool(done))
        except Exception:  # noqa: BLE001 - 不蓋掉原本的錯誤
            logging.getLogger(__name__).exception("貼上申請表：出錯後的操作紀錄也沒寫成")
        raise
    out["batch_no"] = state["no"]
    out["hosts"] = len(hosts)
    row_of = {e["fid"]: e["row"] for e in entries}
    for f in out["failed"]:
        f["row"] = row_of[f["id"]]
    done = set(out["applied_ids"])
    written = [e for e in entries if e["fid"] in done]
    if done:
        write_audit(tableimport.fingerprint_detail(entries, done, plan["_unfinished"]), len(out["failed"]))   # 寫完資料馬上記，之後的整理失敗也不會漏
        try:
            db.expire_all()   # 轉出去之後可能已不在自己權限內：掛附件只帶仍有權限的筆（規則同 _attach_many）
            now = _latest_rows(db)
            ids = [e["fid"] for e in written if e["key"] in now and _rows_scope_ok(user, now[e["key"]], db)]
            out["attach_hosts"] = len({h for e in written if e["fid"] in set(ids)
                                       for h in batchedit.host_names(query.display_host(now[e["key"]][0]))})
            out["attach_ids"], out["attach_denied"] = ids, len(written) - len(ids)
        except Exception:  # noqa: BLE001 - 資料與紀錄都寫好了，不能因為找附件清單失敗而回報套用失敗
            db.rollback()
            logging.getLogger(__name__).exception("貼上申請表：套用後整理可掛附件清單失敗")
    return out


@app.post("/api/attachments/bulk")
async def api_bulk_attachment(request: Request, ids: str = "", name: str = "",
                              kind: str = "其他", db: Session = Depends(get_db),
                              user: User = Depends(require_write_role)):
    """一份檔案掛多筆弱點：raw body＝檔案位元組；ids＝逗號分隔的 finding id。
    實體檔靠 sha256 去重只存一份，建多筆 metadata。逐筆過範圍檢查，略過無權限者。"""
    id_list = [int(x) for x in ids.replace(" ", "").split(",") if x.strip().isdigit()]
    if not id_list:
        raise HTTPException(status_code=400, detail="未選取任何弱點")
    if len(id_list) > batchedit.MAX_ITEMS:
        raise HTTPException(status_code=400, detail=batchedit.too_many_message(len(id_list)))
    clen = request.headers.get("content-length")
    if clen and clen.isdigit() and int(clen) > config.UPLOAD_MAX_BYTES:
        raise HTTPException(status_code=413, detail="檔案過大（上限 %d MB）" % (config.UPLOAD_MAX_BYTES // (1024 * 1024)))
    data = await request.body()
    if not data:
        raise HTTPException(status_code=400, detail="空檔案")
    # 同步的資料庫與檔案寫入丟到執行緒池，不卡住其他人的請求
    return await run_in_threadpool(_attach_many, db, user, id_list, data, name, kind, _client_ip(request))


def _attach_many(db: Session, user, id_list: list, data: bytes, name: str, kind: str, ip) -> dict:
    """批次掛附件。權限看「最新一批、同弱點身分的每一列」（不是傳進來那個舊編號）；
    逐弱點一個交易：附件＋復原紀錄一起 commit；無權限只回 id、不回主機。"""
    applied, skipped, failed = 0, [], []
    uname = getattr(user, "username", None)
    rows_by_key = _latest_rows(db)
    lb_id = batchedit.latest_batch_id(db)
    todo, seen = [], set()
    for fid in id_list:
        f = db.get(Finding, fid)
        if f is None:
            failed.append({"id": fid, "error": "不存在"}); continue
        key = cases.key_str(f)
        if key in seen:
            continue
        seen.add(key)
        rows = rows_by_key.get(key)
        if not rows:
            failed.append({"id": fid, "error": "不在最新一批資料裡"}); continue
        if not _rows_scope_ok(user, rows, db):
            skipped.append({"id": fid, "error": "無權限"}); continue
        todo.append((fid, key, rows[0].id))
    db.rollback()   # 結束查詢用的交易；鎖之前不碰 ORM 屬性
    rec, rec_no, stopped = None, None, 0
    for done, (fid, key, row_id) in enumerate(todo):
        batchedit.yield_to_others(done)
        a = None
        written: list = []
        try:
            batchedit.lock_for_write(db)
            rows = rows_by_key[key]
            if batchedit.latest_batch_id(db) != lb_id:
                db.rollback()
                failed.append({"id": fid, "error": "上傳途中資料換了一批，這筆沒有掛上"}); continue
            actor = _actor_now(db, user)
            if actor is None:
                db.rollback()
                failed += [{"id": x[0], "error": _NOT_WRITTEN_DENIED} for x in todo[done:]]
                break
            for f in rows:
                db.refresh(f)
            if not _rows_scope_ok(actor, rows, db):
                db.rollback()
                skipped.append({"id": fid, "error": "無權限"}); continue
            r = attachments.save_for_finding(db, row_id, data, name, kind, uname, commit=False, written=written)
            if rec is None:
                rec = batchedit.new_batch(db, uname, "attach", "%s：%s" % (r["kind"], r["orig_name"]))
            a = db.get(Attachment, r["id"])
            batchedit.add_item(db, rec, rows[0], None, {"attachment_id": a.id, "stored_name": a.stored_name,
                                                        "uploaded_at": a.uploaded_at.isoformat(),
                                                        "orig_name": a.orig_name})
            no = rec.id
            db.commit()
            written.clear()
            applied, rec_no = applied + 1, no
        except ValueError as e:
            db.rollback()
            if a is not None and a in db:
                db.expunge(a)   # 這筆交易裡重讀出來的物件，rollback 不會自己清掉（編號會被下一筆重用）
            if rec_no is None:
                rec = None
            failed.append({"id": fid, "error": str(e)})
        except OperationalError:
            db.rollback()
            logging.getLogger(__name__).exception("批次上傳中途停止")
            stopped = len(todo) - done
            failed += [{"id": t[0], "error": "資料庫忙碌，沒有掛上"} for t in todo[done:]]
            break
        finally:
            if written:   # 這筆沒 commit 成功：清掉自己剛寫出、沒人參照的檔
                db.rollback()
                for stored in written:
                    attachments.remove_if_unused(db, stored)
                db.rollback()
    detail = "%s %dB skipped=%d failed=%d batch=%s" % (
        (name or "")[:80], len(data), len(skipped), len(failed), rec_no if rec_no is not None else "-")
    message = ""
    if stopped:
        detail += " partial=%d" % stopped
        message = ("部分套用：已掛上 %d 筆（批次號 %d，可到「批次修改紀錄」整批復原），其餘 %d 筆沒有掛上" % (applied, rec_no, stopped)
                   if rec_no is not None else "資料庫忙碌，%d 筆沒有掛上，請稍後再試" % stopped)
    # 只寫一次；寫不進去也要把結果回給使用者
    _audit_after_commit(db, swallow_all=True, username=uname, action="attach_bulk", target=f"count:{applied}",
                        detail=detail, ip=ip)
    return {"applied": applied, "skipped": skipped, "failed": failed, "total": len(id_list),
            "batch_no": rec_no, "partial": bool(stopped), "message": message}


# ── 申請佐證文件（展延／例外的 WBS、理由說明…）：掛弱點(vuln_key)、重匯不洗、對 Excel 唯讀 ──
@app.get("/api/findings/{finding_id}/attachments")
def api_list_attachments(finding_id: int, db: Session = Depends(get_db),
                         user: User = Depends(require_view)):
    f = db.get(Finding, finding_id)
    if f is None:
        raise HTTPException(status_code=404, detail="弱點不存在")
    _require_read(user, _latest_rows(db).get(cases.key_str(f)), db)
    n = _actor_namer(db, user)
    return [_named(n, a, "uploaded_by") for a in attachments.list_for_finding(db, finding_id)]


@app.post("/api/findings/{finding_id}/attachments")
async def api_upload_attachment(finding_id: int, request: Request, name: str = "",
                                kind: str = "其他", db: Session = Depends(get_db),
                                user: User = Depends(require_write_role)):
    """上傳一個附件：raw body＝檔案位元組，檔名/類型走 query（避免相依 python-multipart）。"""
    _f = db.get(Finding, finding_id)
    if _f is None:
        raise HTTPException(status_code=404, detail="弱點不存在")
    key = cases.key_str(_f)
    _require_key(user, _latest_rows(db).get(key), db)   # 不看傳進來那個舊編號的負責人
    clen = request.headers.get("content-length")
    if clen and clen.isdigit() and int(clen) > config.UPLOAD_MAX_BYTES:
        raise HTTPException(status_code=413, detail="檔案過大（上限 %d MB）" % (config.UPLOAD_MAX_BYTES // (1024 * 1024)))
    data = await request.body()
    # 等寫入鎖可能要幾秒，丟到執行緒池不卡住其他人的請求
    return await run_in_threadpool(_attach_one, db, user, finding_id, key, data, name, kind, _client_ip(request))


def _attach_one(db: Session, user, finding_id: int, key: str, data: bytes, name: str, kind: str, ip) -> dict:
    """單筆上傳：鎖內重驗，附件與稽核同一個交易。"""
    db.rollback()
    written: list = []
    try:
        with _one_write(db):
            rows = _locked_rows(db, key)
            _require_key(user, rows, db)
            uname = getattr(user, "username", None)
            r = attachments.save_for_finding(db, rows[0].id if rows else finding_id, data, name, kind, uname,
                                             commit=False, written=written)
            security.log_audit(db, username=uname, action="attach_add", target=f"vuln:{r['vuln_key']}",
                               detail=f"{r['kind']} {r['orig_name']} {r['size']}B", ip=ip)
    except Exception:
        for stored in written:   # 已 rollback，清掉這次自己寫出、沒人參照的檔
            attachments.remove_if_unused(db, stored)
        raise
    return _named(_actor_namer(db, user), r, "uploaded_by")


@app.get("/api/attachments/{att_id}/download")
def api_download_attachment(att_id: int, db: Session = Depends(get_db),
                            user: User = Depends(require_view)):
    a = db.get(Attachment, att_id)
    if a is None:
        raise HTTPException(status_code=404, detail="附件不存在")
    _require_read(user, _latest_rows(db).get(a.vuln_key), db)
    got = attachments.get_file(db, att_id)
    if not got:
        raise HTTPException(status_code=404, detail="附件不存在")
    a, path = got
    return FileResponse(str(path), media_type="application/octet-stream", filename=a.orig_name)


@app.delete("/api/attachments/{att_id}")
def api_delete_attachment(att_id: int, request: Request, db: Session = Depends(get_db),
                          user: User = Depends(require_write_role)):
    gone = HTTPException(status_code=404, detail="附件不存在")
    a = db.get(Attachment, att_id)
    if a is None:
        raise gone
    key = a.vuln_key
    seen = (a.vuln_key, a.stored_name, a.uploaded_at)
    _require_key(user, _latest_rows(db).get(key), db)
    db.rollback()
    with _one_write(db):
        rows = _locked_rows(db, key)
        # 編號會被資料庫重複使用：鎖內重讀，檔案與時間都對得上才是剛剛驗過權限的那一筆
        a = db.get(Attachment, att_id)
        if a is None or (a.vuln_key, a.stored_name, a.uploaded_at) != seen:
            raise gone
        _require_key(user, rows, db)
        what = f"刪除 {a.kind} {a.orig_name}"
        stored = attachments.delete_row(db, att_id)
        security.log_audit(db, username=getattr(user, "username", None), action="attach_del",
                           target=f"vuln:{key}", detail=what, ip=_client_ip(request))
    attachments.remove_if_unused(db, stored)   # commit 成功後才刪實體檔
    return {"deleted": True}


# ── AD／權限設定（Super Admin 專用；存 DB，畫面可編輯、免重部署）──
@app.get("/api/ad-settings")
def api_get_ad_settings(db: Session = Depends(get_db), user: User = Depends(require_super)):
    cfg = appsettings.get_ad_config(db)
    cfg["presets"] = appsettings.get_ldap_presets(db)   # 站點→IP（存 DB，可編輯；公開碼不放內網 IP）
    return cfg


@app.post("/api/ad-settings")
def api_set_ad_settings(body: dict, request: Request, db: Session = Depends(get_db),
                        user: User = Depends(require_super)):
    global _last_open
    if isinstance(body, dict) and "presets" in body:
        appsettings.set_ldap_presets(db, body.get("presets") or [])   # 站點 IP 存 DB
    cfg = appsettings.set_ad_config(db, body or {})
    _last_open = None   # 剛改過：舊值作廢，下次讀成功前一律要求登入
    _audit_after_commit(db, username=getattr(user, "username", None), action="ad_settings",
                       detail="enabled=%s servers=%s" % (cfg.get("enabled"), cfg.get("servers")),
                       ip=_client_ip(request))
    return cfg


class AdTestIn(BaseModel):
    login: str
    password: str
    config: dict | None = None   # 可帶「尚未儲存」的設定來試


@app.post("/api/ad-test")
def api_ad_test(body: AdTestIn, db: Session = Depends(get_db), user: User = Depends(require_super)):
    """測試連線：用給的帳密對 AD 試綁定，回成功/失敗＋讀到的 displayName/部門。"""
    cfg = appsettings.get_ad_config(db)
    if body.config:
        for k, v in body.config.items():
            if k in appsettings.AD_DEFAULTS:
                cfg[k] = v
    return ad.test_connection(cfg, body.login, body.password)


@app.get("/api/users")
def api_list_users(db: Session = Depends(get_db), user: User = Depends(require_super)):
    from sqlalchemy import select as _sel
    rows = db.execute(_sel(User).order_by(User.role, User.username)).scalars().all()
    return [{"id": u.id, "username": u.username, "display_name": u.display_name,
             "email": u.email, "department": u.department,
             "role": config.canon_role(u.role), "is_active": u.is_active,
             "weekly_report": bool(u.weekly_report), "note": u.note,
             # 匯入 AD 名單（V2.111）
             "employee_id": u.employee_id, "ad_department": u.ad_department,
             "manager_name": u.manager_name, "manager_email": u.manager_email,
             "email_source": u.email_source, "email_note": u.email_note,
             "ad_conflict": u.ad_conflict, "ad_bound_by": u.ad_bound_by,
             "department_source": u.department_source,
             "email_checked_at": u.email_checked_at.isoformat(timespec="seconds") if u.email_checked_at else None}
            for u in rows]


class UserRoleIn(BaseModel):
    role: str | None = None          # super_admin/dept_admin/user
    department: str | None = None    # 設定窗口負責的部門
    email: str | None = None         # 收件人涵蓋率：Super Admin 可手補負責人信箱
    is_active: bool | None = None
    weekly_report: bool | None = None  # 每週部門週報開關（通常本人自管，super 也可代設）
    note: str | None = None          # 帳號註解（員編_姓名_部門_用途）
    approval_no: str | None = None   # 指派弱點管理員要核准單號＋原因
    reason: str | None = None


# ── 角色設定（W23）：指派、撤銷、暫停後重新確認、清單匯出 ──
class RoleGrantIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    user_id: int
    role: str
    departments: list[str] | None = None
    approval_no: str | None = None
    reason: str | None = None


class RoleRevokeIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    user_id: int
    role: str


class RoleReconfirmIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    grant_id: int
    departments: list[str] | None = None
    approval_no: str | None = None
    reason: str | None = None


def _switch_role(db, actor, u, before: str, after: str, approval_no, reason, ip) -> None:
    """帳號管理／本地帳號改角色：先撤舊的、再指派新的。"""
    who = getattr(actor, "username", None)
    if before in roles.GRANTABLE:
        u.role = before
    roles.drop_base_roles(db, who, u, after, ip)
    if after in roles.GRANTABLE:
        roles.grant(db, who, u, after, None, approval_no, reason, ip)
    else:
        u.role = after


def _lock_admins(db: Session, actor) -> None:
    """改帳號／角色的端點第一步：拿寫入鎖後重讀，並確認操作者自己還是管理員（可能剛被別人撤掉）。"""
    aid = getattr(actor, "id", None)
    roles.lock_admins(db)
    if aid is None or _open_mode(db):
        return
    me = db.get(User, aid)
    if me is None or not me.is_active or config.canon_role(me.role) != config.ROLE_SUPER:
        raise HTTPException(status_code=403, detail="你的管理員權限剛剛被移除，這次沒有執行")


def _move_window(db: Session, actor, u, new_dept, ip) -> bool:
    """部門窗口換部門要走指派檢查（部門清單、人數上限、指派紀錄一起改）。不是窗口回 False，由呼叫端照舊寫。"""
    if not any(g.role == config.ROLE_DEPT_ADMIN for g in roles.grants_of(db, u.id)) \
            and config.canon_role(u.role) != config.ROLE_DEPT_ADMIN:
        return False
    if not new_dept:
        db.rollback()
        raise HTTPException(status_code=400, detail="部門窗口一定要有部門；要清空請先改角色")
    _role_change_nocommit(db, lambda: roles.grant(db, getattr(actor, "username", None), u, config.ROLE_DEPT_ADMIN,
                                                  [new_dept], None, None, ip))
    return True


def _role_change(db: Session, fn):
    """角色異動：任何一步擋下就整個 rollback，訊息原樣回給畫面。"""
    try:
        fn()
    except ValueError as e:
        db.rollback()
        raise HTTPException(status_code=400, detail=str(e))
    db.commit()


def _role_change_nocommit(db: Session, fn):
    try:
        fn()
    except ValueError as e:
        db.rollback()
        raise HTTPException(status_code=400, detail=str(e))


def _check_role_changes(db: Session) -> None:
    """名錄有異動後：部門／主管變了的人暫停非預設角色（失敗記 log，不擋原本的作業）。"""
    try:
        identity.refresh(db)
        roles.check_changes(db)
    except Exception:  # noqa: BLE001
        db.rollback()
        import logging
        logging.getLogger("webvuln.roles").exception("名錄異動暫停角色失敗")


@app.get("/api/roles")
def api_roles(db: Session = Depends(get_db), user: User = Depends(require_super)):
    items = roles.listing(db)
    db.commit()
    users = [{"id": u.id, "username": u.username, "name": u.display_name, "department": u.department}
             for u in db.execute(select(User).where(User.is_active.is_(True)).order_by(User.username)).scalars().all()
             if not u.username.startswith(roles.MAIL_ONLY)]
    return {"grants": items, "users": users, "departments": roles.known_departments(db),
            "suggestions": roles.manager_suggestions(db), "mismatches": roles.dept_mismatches(db)}


@app.post("/api/roles/grant")
def api_role_grant(body: RoleGrantIn, request: Request, db: Session = Depends(get_db),
                   user: User = Depends(require_super)):
    _lock_admins(db, user)
    u = db.get(User, body.user_id)
    if u is None:
        raise HTTPException(status_code=404, detail="帳號不存在")
    _role_change(db, lambda: roles.grant(db, user.username, u, body.role, body.departments,
                                          body.approval_no, body.reason, _client_ip(request)))
    return {"ok": True}


@app.post("/api/roles/revoke")
def api_role_revoke(body: RoleRevokeIn, request: Request, db: Session = Depends(get_db),
                    user: User = Depends(require_super)):
    _lock_admins(db, user)
    u = db.get(User, body.user_id)
    if u is None:
        raise HTTPException(status_code=404, detail="帳號不存在")
    _role_change(db, lambda: roles.revoke(db, user.username, u, body.role, _client_ip(request)))
    return {"ok": True}


@app.post("/api/roles/reconfirm")
def api_role_reconfirm(body: RoleReconfirmIn, request: Request, db: Session = Depends(get_db),
                       user: User = Depends(require_super)):
    from .models import RoleGrant
    _lock_admins(db, user)
    g = db.get(RoleGrant, body.grant_id)
    if g is None:
        raise HTTPException(status_code=404, detail="找不到這筆角色")
    _role_change(db, lambda: roles.reconfirm(db, user.username, g, body.approval_no, body.reason,
                                              body.departments, _client_ip(request)))
    return {"ok": True}


@app.get("/api/roles/unresolved")
def api_unresolved(db: Session = Depends(get_db), user: User = Depends(require_super)):
    """認不出負責人的列（同名又沒有員編可對），加上指定的那一位已停用、還有同名在職者的列。"""
    cands, items = {}, []
    gone = directory.disabled_owner_rows(db)
    gone_ids = {f.id for f, _k in gone}
    for f, k in identity.unresolved(db) + gone:
        if k not in cands:
            cands[k] = identity.candidates(db, k)
        items.append({"finding_id": f.id, "sheet_key": f.sheet_key, "host": query.display_host(f), "name": f.name,
                      "severity": f.severity, "department": f.department, "owner": f.owner,
                      "close_status": f.close_status, "candidates": cands[k], "owner_disabled": f.id in gone_ids})
    items.sort(key=lambda x: (x["close_status"] == logic.CLOSE_DONE, x["owner"] or "", x["host"] or ""))
    return {"items": items}


class OwnerEmpIn(BaseModel):
    finding_id: int
    employee_id: str


@app.post("/api/roles/unresolved/assign")
def api_assign_owner_emp(body: OwnerEmpIn, request: Request, db: Session = Depends(get_db),
                         user: User = Depends(require_super)):
    """指定這一列的負責人是哪一位（同一個弱點的同名列一起套用；重匯不會洗掉）。指定錯了可以再指定一次。"""
    _lock_admins(db, user)
    f = db.get(Finding, body.finding_id)
    batch = query.latest_batch(db)
    if f is None or batch is None or f.batch_id != batch.id:
        raise HTTPException(status_code=404, detail="這一列已經不在最新資料裡，請重新整理")
    key = names.owner_key(f.owner)
    emp = body.employee_id.strip()
    if emp not in {c["employee_id"] for c in identity.candidates(db, key)}:
        raise HTTPException(status_code=400, detail="這個員編不是「%s」的其中一位" % (f.owner or ""))
    identity.pick(db, {cases.key_str(f)}, SimpleNamespace(employee_id=emp, chinese_name=key))
    detail = "finding=%d 主機=%s 負責人=%s 員編=%s" % (f.id, f.host or "", f.owner, emp)
    entry = AuditLog(username=user.username, action="owner_emp_assign", target="finding:%d" % f.id,
                     detail=detail[:500], ip=_client_ip(request))
    db.add(entry)
    db.commit()
    return {"ok": True}


@app.get("/api/roles/export")
def api_role_export(request: Request, db: Session = Depends(get_db), user: User = Depends(require_super)):
    """權限清單匯出（每季覆核用）。"""
    from openpyxl import Workbook
    from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
    items = roles.listing(db)
    wb = Workbook()
    ws = wb.active
    ws.title = "權限清單"
    cols = [("username", "帳號"), ("name", "姓名"), ("role_label", "角色"), ("departments", "部門"),
            ("status", "狀態"), ("approval_no", "核准單號"), ("reason", "原因"), ("granted_by", "指派人"),
            ("granted_at", "指派時間"), ("suspend_reason", "暫停原因"), ("is_active", "帳號啟用")]
    ws.append([c[1] for c in cols])
    zh = {"active": "生效", "suspended": "暫停待確認"}
    for it in items:
        row = []
        for key, _label in cols:
            v = it.get(key)
            if key == "departments":
                v = "、".join(v or [])
            elif key == "status":
                v = zh.get(v, v)
            elif key == "is_active":
                v = "是" if v else "否"
            v = ILLEGAL_CHARACTERS_RE.sub("", str(v or ""))
            row.append("'" + v if v[:1] in ("=", "+", "-", "@") else v)
        ws.append(row)
    buf = io.BytesIO()
    wb.save(buf)
    db.commit()
    _audit_after_commit(db, username=user.username, action="role_export", detail="count=%d" % len(items),
                        ip=_client_ip(request))
    return Response(content=buf.getvalue(),
                    media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": 'attachment; filename="role_list_%s.xlsx"' % dt.date.today().strftime("%Y%m%d")})


@app.post("/api/users/{user_id}/role")
def api_set_user_role(user_id: int, body: UserRoleIn, request: Request,
                      db: Session = Depends(get_db), user: User = Depends(require_super)):
    _lock_admins(db, user)
    u = db.get(User, user_id)
    if u is None:
        raise HTTPException(status_code=404, detail="帳號不存在")
    if body.role is not None and body.role not in (config.ROLE_SUPER, config.ROLE_DEPT_ADMIN, config.ROLE_USER):
        raise HTTPException(status_code=400, detail="未知角色")
    before_role = config.canon_role(u.role)
    if body.is_active is False and roles.is_last_admin(db, u):
        raise HTTPException(status_code=400, detail=roles.LAST_ADMIN)
    if body.department is not None:
        new_dept = deptmap.clean(body.department) or None
        moved = new_dept != (u.department or None) and body.role in (None, before_role) \
            and _move_window(db, user, u, new_dept, _client_ip(request))
        if not moved:
            if new_dept != (u.department or None):   # 手填部門：之後 AD 登入／匯入不覆蓋；清空＝交回 AD 自動對應（V2.112）
                u.department_source = deptmap.SRC_MANUAL if new_dept else None
            u.department = new_dept
    if body.email is not None:
        new_mail = body.email.strip() or None
        if (new_mail or "") != (u.email or ""):
            # 手填的信箱：之後匯入 AD 名單不覆蓋（V2.111）；清空＝交回 AD 名單管
            u.email_source = adimport.SRC_MANUAL if new_mail else None
            u.email_note = None
        u.email = new_mail
    if body.is_active is not None:
        u.is_active = body.is_active
    if body.weekly_report is not None:
        u.weekly_report = body.weekly_report
    if body.note is not None:
        u.note = body.note.strip() or None
    if body.role is not None and body.role != before_role:
        _role_change(db, lambda: _switch_role(db, user, u, before_role, body.role, body.approval_no,
                                              body.reason, _client_ip(request)))
    if config.canon_role(u.role) not in (config.ROLE_SUPER, config.ROLE_DEPT_ADMIN):
        u.weekly_report = False
    db.commit()
    _audit_after_commit(db, username=getattr(user, "username", None), action="set_user_role",
                       target=f"user:{u.username}", detail=f"role={u.role} dept={u.department} email={'Y' if u.email else 'N'}",
                       ip=_client_ip(request))
    return {"id": u.id, "username": u.username, "role": config.canon_role(u.role),
            "department": u.department, "email": u.email, "weekly_report": bool(u.weekly_report)}


@app.post("/api/users/{user_id}/dept-lock")
def api_lock_user_dept(user_id: int, request: Request, db: Session = Depends(get_db),
                       user: User = Depends(require_super)):
    """「固定為手填」（V2.112）：不改部門文字，只把來源設成手填，之後 AD 登入／匯入／清理都不會再改。"""
    u = db.get(User, user_id)
    if u is None:
        raise HTTPException(status_code=404, detail="帳號不存在")
    if not (u.department or "").strip():
        raise HTTPException(status_code=400, detail="部門是空的，請先填部門")
    before = u.department_source
    u.department_source = deptmap.SRC_MANUAL
    db.commit()
    _audit_after_commit(db, username=getattr(user, "username", None), action="dept_lock", target=f"user:{u.username}",
                       detail="dept=%s source: %s → manual" % (u.department, before or "（空）"), ip=_client_ip(request))
    return {"id": u.id, "department": u.department, "department_source": u.department_source}


# ── Email／SMTP 設定（Super Admin 專用；存 DB，畫面可編輯、免重部署）──
@app.get("/api/email-settings")
def api_get_email_settings(db: Session = Depends(get_db), user: User = Depends(require_super)):
    return appsettings.get_email_config(db)


@app.post("/api/email-settings")
def api_set_email_settings(body: dict, request: Request, db: Session = Depends(get_db),
                           user: User = Depends(require_super)):
    cfg = appsettings.set_email_config(db, body or {})
    _audit_after_commit(db, username=getattr(user, "username", None), action="email_settings",
                       detail="enabled=%s host=%s" % (cfg.get("enabled"), cfg.get("smtp_host")),
                       ip=_client_ip(request))
    return cfg


class EmailTestIn(BaseModel):
    to: str | None = None   # 預設寄給自己


@app.post("/api/email-test")
def api_email_test(body: EmailTestIn, request: Request, db: Session = Depends(get_db),
                   user: User = Depends(require_super)):
    """寄一封測試信（確認伺服器連得上 relay）。"""
    hooks = _send_hooks(request)
    cfg = appsettings.get_email_config(db)
    return mailer.send_test(cfg, user, body.to, hooks=hooks)


def _partial_note(s: dict) -> str:
    """部分被拒不算在失敗裡，操作紀錄有才另記。"""
    return " partial=%d" % s["partial"] if s.get("partial") else ""


def _audit_sent_but_busy(db: Session, request: Request, username, action: str, detail: str) -> None:
    """寄過信之後遇忙（要回 503）：仍留下是誰寄的；寫不進去由 _audit_after_commit 記 log。"""
    if not request.state.send_started:
        return
    db.rollback()
    _audit_after_commit(db, swallow_all=True, username=username, action=action,
                        detail="寄送中遇忙，結果看寄送紀錄 " + detail, ip=_client_ip(request))


def _require_send_role(user, db) -> str | None:
    """一鍵發送：限 Super Admin 或部門窗口(dept_admin)。回傳發送範圍部門（窗口＝自己部門；super＝None）。
    窗口一定要有部門，否則寄送範圍會變成全公司。"""
    if _open_mode(db):
        return None
    perm = access.perm_for(db, user)
    if perm.write_all:
        return None
    if perm.write_depts:
        return next(iter(perm.write_depts))
    if _window_without_dept(user):
        raise HTTPException(status_code=403, detail=_NO_DEPT_DENIED)
    raise HTTPException(status_code=403, detail="需最高權限或部門窗口才能發送")


def _mail_viewer(user, db) -> str | None:
    """寄送輪的可見範圍：None＝最高管理員（全部）；字串＝部門窗口的部門。沒設部門的窗口由
    _require_send_role 擋 403，不會拿到 None。"""
    return _require_send_role(user, db)


def _need_reload(body) -> JSONResponse | None:
    """舊網頁快取送來的寄信請求（沒有 request_id／expected_last_run_id）→ 400，不寄。"""
    if body is None or not body.request_id or "expected_last_run_id" not in body.model_fields_set:
        return JSONResponse(status_code=400, content={"detail": "請重新整理網頁", "code": "need_reload"})
    return None


@app.get("/api/send-reminders/preview")
def api_send_reminders_preview(department: str | None = None, db: Session = Depends(get_db),
                               user: User = Depends(require_write_role)):
    """一鍵發送預覽：依負責人分組、解析收件人（本人／轉窗口／跳過），不寄信。
    部門窗口只看自己部門；super 可帶 department 篩選、否則全部。"""
    scope = _require_send_role(user, db)
    dept = scope if scope is not None else department
    cfg = appsettings.get_email_config(db)
    plan = mailer.build_plan(db, cfg, department=dept)
    from_addr = mailer.sender_from(cfg, user)
    viewer = _mail_viewer(user, db)
    return {
        "last_run_id": mailer.last_run_id(db, "reminders", dept or None),
        "recent_runs": mailer.recent_runs(db, dt.datetime.now(), viewer, "reminders", dept or None),
        "enabled": bool(cfg.get("enabled")),
        "configured": bool((cfg.get("smtp_host") or "").strip()),
        "from": from_addr,
        "cc_self": bool(cfg.get("cc_self")),
        "scope": dept or "全部",
        "plan": plan,
    }


class SendRemindersIn(BaseModel):
    owners: list[str] | None = None   # 只寄這些負責人；None＝全部（非 skip）
    department: str | None = None     # super 可指定；窗口一律自己部門
    request_id: Annotated[str, StringConstraints(max_length=64)] | None = None   # 缺→400（舊網頁快取）
    expected_last_run_id: int | None = None                                     # 欄位必須出現；沒寄過給 null


@app.post("/api/send-reminders")
def api_send_reminders(body: SendRemindersIn, request: Request, db: Session = Depends(get_db),
                       user: User = Depends(require_write_role)):
    """一鍵發送：伺服器直連公司 relay 寄出催辦信。回寄送摘要。"""
    scope = _require_send_role(user, db)
    old_page = _need_reload(body)
    if old_page is not None:
        return old_page
    dept = scope if scope is not None else body.department
    hooks = _send_hooks(request)
    cfg = appsettings.get_email_config(db)
    username = getattr(user, "username", None)     # 寄送中會 rollback，先取出
    try:
        summary = mailer.send_plan(db, cfg, user, selected_owners=body.owners, department=dept,
                                   request_id=body.request_id, expected_last_run_id=body.expected_last_run_id,
                                   hooks=hooks, viewer_dept=_mail_viewer(user, db))
    except automail.RunRefused as e:
        return JSONResponse(status_code=409, content=e.body)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except OperationalError:
        _audit_sent_but_busy(db, request, username, "send_reminders", "dept=%s" % (dept or "全部"))
        raise
    if summary["replayed"]:   # 同一個請求重送：沒有再寄，不重複記操作紀錄
        return summary
    missed = _audit_after_commit(db, swallow_all=True, username=username, action="send_reminders",
                       detail="sent=%d fallback=%d skipped=%d failed=%d dept=%s" % (
                           summary["sent"], summary["fallback"], summary["skipped"],
                           summary["failed"], dept or "全部") + _partial_note(summary),
                       ip=_client_ip(request))
    summary["record_pending"] = missed   # 只代表「操作紀錄沒寫入」
    return summary


@app.get("/api/send-reminders/sample")
def api_send_reminders_sample(owner: str | None = None, department: str | None = None,
                             db: Session = Depends(get_db), user: User = Depends(require_write_role)):
    """寄前看範例信：回一封（預設計畫中第一位）的主旨與內文。"""
    scope = _require_send_role(user, db)
    dept = scope if scope is not None else department
    cfg = appsettings.get_email_config(db)
    return mailer.build_sample(db, cfg, owner=owner, department=dept)


# ── 我的操作紀錄（本人自查：何時申請/上傳/變更了什麼）──
_ACTION_LABEL = {
    "set_overlay": "變更弱點（負責人／備註／預計完成／進度）",
    "bulk_overlay": "批次變更弱點",
    "bulk_undo": "復原批次修改",
    "transfer": "轉單（負責人與部門一起換）",
    "transfer_bulk": "整批轉單",
    "transfer_undo": "收回轉單",
    "transfer_resolve": "處理與 Excel 不一致",
    "transfer_synced": "資安 Excel 已更新，轉單值改跟 Excel",
    "transfer_restored": "刪掉匯入，恢復轉單值",
    "table_import": "貼上申請表匯入",
    "attach_add": "上傳佐證文件",
    "attach_bulk": "批次上傳佐證文件",
    "attach_del": "刪除佐證文件",
    "import": "匯入彙總表",
    "send_reminders": "寄送催辦信",
    "purge_orphans": "清除已消失紀錄",
    "ad_settings": "變更 AD 設定",
    "email_settings": "變更 Email 設定",
    "general_settings": "變更系統設定",
    "set_user_role": "變更帳號權限",
    "dept_query": "查同部門落點",
    "login": "登入",
    "logout": "登出",
    "login_failed": "登入失敗",
    "auto_mail_settings": "變更自動寄信排程",
    "auto_mail_test": "自動寄信：寄範例測試信",
    "auto_mail_test_run": "自動寄信：完整測試寄送",
    "auto_mail_run_now": "自動寄信：立即寄出",
    "auto_mail_run": "自動寄信：排程寄出",
    "auto_mail_missed": "自動寄信：漏寄",
    "auto_mail_interrupted": "自動寄信：寄送中斷",
    "auto_mail_pause": "自動寄信：暫停本週",
    "auto_mail_escalate": "自動寄信：切換主管副本",
    "owner_follow_source": "來源換人，負責人跟著換",
    "owner_follow_restored": "恢復指定的負責人（來源回到記得的名字）",
    "owner_emp_assign": "指定負責人是哪一位（員編）",
    "auto_resolve_submit": "送審中自動解除",
    "auto_resolve_confirm": "資安確認結案自動解除",
    "recompute_rules": "依新判斷規則重算",
    "delete_batch": "刪除匯入批次",
    "case_backup": "匯出承辦狀態備份",
    "case_restore": "還原承辦狀態",
    "export": "匯出資料",
    "ad_import": "匯入 AD 名單",
    "ad_import_pick": "匯入 AD 名單：指定人員",
    "fetch_ad_mails": "從 AD 補齊信箱",
    "directory_login_sync": "登入時同步員工名錄",
    "directory_source_convert": "名錄資料來源改為 AD 匯入",
    "directory_person_save": "儲存名錄人員",
    "directory_group_save": "儲存名錄群組",
    "directory_group_delete": "刪除名錄群組",
    "dept_auto_change": "部門自動對應",
    "dept_legacy_cleanup": "舊部門名稱自動整理",
    "dept_lock": "鎖定帳號部門",
    "local_user": "新增／修改本機帳號",
    "delete_user": "刪除帳號",
    "seed_test_users": "建立測試帳號",
    "role_grant": "授予角色",
    "role_revoke": "收回角色",
    "role_review": "角色需要複查",
    "role_suspend": "角色暫停",
    "role_export": "匯出角色清單",
    "send_weekly": "寄送週報",
    "set_my_weekly": "設定自己是否收週報",
    "feedback_add": "新增意見回饋",
    "feedback_handle": "處理意見回饋",
    "feedback_settings": "變更意見回饋設定",
    "feedback_confidential": "變更意見回饋的機密設定",
}


def _bulk_text(detail) -> str:
    """批次變更的紀錄轉白話：「改了 處理進度；送出 10 筆，變更 8、沒變 2、失敗 0」（V3.001）。看不懂就原樣。"""
    import re as _re
    d = detail or ""
    m = _re.search(r"fields=\[(.*?)\]", d)
    nums = dict(_re.findall(r"(requested|changed|unchanged|skipped|failed)=(\d+)", d))
    if not m or not nums:
        return d
    lab = {"progress": "處理進度", "note": "追蹤備註", "target_date": "預計完成日", "owner": "負責人", "department": "部門"}
    fs = [lab.get(x.strip(" '\""), x.strip(" '\"")) for x in m.group(1).split(",") if x.strip()]
    no = _re.search(r"batch=(\d+)", d)
    return ("批次號 %s：" % no.group(1) if no else "") + "改了 %s；送出 %s 筆，變更 %s、沒變 %s、略過 %s、失敗 %s" % (
        "、".join(fs) or "（無）", nums.get("requested", "?"), nums.get("changed", "?"), nums.get("unchanged", "?"),
        nums.get("skipped", "0"), nums.get("failed", "0"))


@app.get("/api/my-activity")
def api_my_activity(limit: int = 300, db: Session = Depends(get_db),
                    user: User = Depends(require_view)):
    """本人操作紀錄（一般＝只看自己；部門窗口＝自己＋本部門成員；super＝全部）。"""
    role = config.canon_role(getattr(user, "role", ""))
    uname = getattr(user, "username", None)
    is_open = _open_mode(db)
    perm = None if is_open else access.perm_for(db, user)
    everyone = is_open or perm.view_all   # R1、R2（稽核唯讀調閱）
    q = select(AuditLog).order_by(AuditLog.at.desc()).limit(max(1, min(2000, limit)))
    if not everyone:
        if role == config.ROLE_DEPT_ADMIN and getattr(user, "department", None):
            members = db.execute(select(User.username).where(User.department == user.department)).scalars().all()
            names = set(members) | ({uname} if uname else set())
            q = select(AuditLog).where(AuditLog.username.in_(names)).order_by(AuditLog.at.desc()).limit(max(1, min(2000, limit)))
        else:
            q = select(AuditLog).where(AuditLog.username == uname).order_by(AuditLog.at.desc()).limit(max(1, min(2000, limit)))
    rows = db.execute(q).scalars().all()
    if not everyone and role == config.ROLE_DEPT_ADMIN:
        # 別人（含同部門的管理員／稽核／主管）的紀錄只列「自己看得到的弱點」那些；系統管理、匯出等不列
        visible = _latest_rows(db)
        wider = set(db.execute(select(User.username).where(User.role.in_((config.ROLE_SUPER, "admin")))).scalars())
        wider |= set(db.execute(select(User.username).join(RoleGrant, RoleGrant.user_id == User.id).where(
            RoleGrant.role.in_((roles.COMPANY, roles.MANAGER)), RoleGrant.status == "active")).scalars())

        def shown(a):
            if a.username == uname:
                return True
            if (a.target or "").startswith("vuln:") and _can_read(user, visible.get(a.target[5:]), db):
                return True
            # 同部門承辦的佐證動作照列（檔名由下面 attach_mask 依範圍遮掉）
            return a.action.startswith("attach") and a.username not in wider
        rows = [a for a in rows if shown(a)]
    # V3.001（U13）：對象顯示「主機／弱點」、內容顯示白話（不再給內部代碼與程式格式）
    from .changes import attach_mask, audit_text
    see_all = everyone
    latest_rows: dict = {}
    if not see_all and any(a.action in ("attach_add", "attach_del") for a in rows):
        latest_rows = _latest_rows(db)   # 整批讀一次就好
    from .models import Case
    keys = {(a.target or "")[5:] for a in rows if (a.target or "").startswith("vuln:")}
    names: dict = {}
    if keys:
        lb = query.latest_batch(db)
        if lb is not None:   # 只查要的那幾筆（row_key 有索引），不整批載入（Antigravity 檢核 #21）
            kl = list(keys)
            for n in range(0, len(kl), 500):
                for f in db.execute(select(Finding).where(Finding.batch_id == lb.id,
                                                          Finding.row_key.in_(kl[n:n + 500]))).scalars().all():
                    k = cases.key_str(f)
                    if k in keys and k not in names:
                        names[k] = "／".join(x for x in (query.display_host(f), f.name or f.plugin_id) if x)
        miss = list(keys - set(names))
        for n in range(0, len(miss), 500):
            for c in db.execute(select(Case).where(Case.vuln_key.in_(miss[n:n + 500]))).scalars().all():
                names[c.vuln_key] = "／".join(x for x in (c.host, c.plugin_id) if x) + "（已不在最新一批）"
    # 紀錄內文可能寫了員編（指定負責人、名單匯入、寄信設定…）：只有最高管理員看完整的
    scrub = None if is_open or _is_super(user) else directory.emp_scrubber(db)
    who = _actor_namer(db, user)
    out = []
    for a in rows:
        tgt = (a.target or "")
        vuln = tgt.startswith("vuln:")
        if vuln:
            tgt = names.get(tgt[5:], tgt[5:])
        det = audit_text(a.detail) if vuln else a.detail
        masked = attach_mask(a, me=uname, see_all=see_all, sees=lambda k: _can_read(user, latest_rows.get(k), db))
        if masked:
            det = masked
        if a.action == "bulk_overlay":
            det, tgt = _bulk_text(a.detail), ""
        elif a.action == "bulk_undo":
            tgt = ""
        elif a.action == tableimport.AUDIT_ACTION:   # 內容指紋不給人看，只顯示白話那句
            try:
                det, tgt = json.loads(a.detail or "{}").get("summary") or "", ""
            except (ValueError, AttributeError):
                tgt = ""
        if not who.full and tgt.startswith("user:"):   # 角色／帳號異動的對象也是帳號
            tgt = "user:%s" % who.name(tgt[5:])
        if scrub:
            det = scrub(det)
            tgt = tgt if vuln else scrub(tgt)
        out.append({"at": a.at.isoformat(timespec="seconds") if a.at else None,
                    "username": who.name(a.username), "action": a.action,
                    "action_label": _ACTION_LABEL.get(a.action, a.action),
                    "target": tgt, "detail": det})
    return {"scope": "全部" if everyone else
            ("本部門" if role == config.ROLE_DEPT_ADMIN else "本人"), "items": out}


# ── 發信紀錄（Super Admin）──
@app.get("/api/mail-log")
def api_mail_log(limit: int = 300, db: Session = Depends(get_db), user: User = Depends(require_super)):
    rows = db.execute(select(MailLog).order_by(MailLog.sent_at.desc())
                      .limit(max(1, min(2000, limit)))).scalars().all()
    return [{"id": m.id, "run_id": m.run_id,
             "sent_at": m.sent_at.isoformat(timespec="seconds") if m.sent_at else None,
             "sender": m.sender, "owner": m.owner, "to": m.to, "cc": m.cc,
             "mode": m.mode, "status": m.status, "count": m.count, "error": m.error}
            for m in rows]


# ── 一般系統設定（Super Admin）：session 時數等 ──
@app.get("/api/general-settings")
def api_get_general_settings(db: Session = Depends(get_db), user: User = Depends(require_real_super)):
    cfg = dict(appsettings.get_general_config(db))
    cfg["allowed_email_domains_effective"] = directory.allowed_domains(db) or []
    cfg.update(_backup_stall_effective(db))
    return cfg


def _backup_stall_effective(db: Session) -> dict:
    """畫面要看得出實際生效的秒數、是不是被環境變數蓋掉。"""
    return {"backup_stall_seconds_effective": appsettings.backup_stall_seconds(db),
            "backup_stall_env_override": config.BACKUP_STALL_SECONDS_ENV is not None}


@app.post("/api/general-settings")
def api_set_general_settings(body: dict, request: Request, db: Session = Depends(get_db),
                             user: User = Depends(require_real_super)):
    """一般系統設定：要實際登入的最高管理員（免登入匿名不行，檢核 #17）。"""
    try:
        cfg = appsettings.set_general_config(db, body or {})
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    _audit_after_commit(db, username=getattr(user, "username", None), action="general_settings",
                       detail="session_ttl_hours=%s submit_stale_days=%s confirm_stale_days=%s directory_stale_days=%s domains=%s backup_stall_seconds=%s backup_alert_repeat_hours=%s" % (
                           cfg.get("session_ttl_hours"), cfg.get("submit_stale_days"), cfg.get("confirm_stale_days"),
                           cfg.get("directory_stale_days"), cfg.get("allowed_email_domains"),
                           cfg.get("backup_stall_seconds"), cfg.get("backup_alert_repeat_hours")),
                       ip=_client_ip(request))
    return dict(cfg, **_backup_stall_effective(db))


# ── 收件人涵蓋率：Super Admin 用自己帳密，一次從 AD 補齊負責人信箱 ──
class FetchMailsIn(BaseModel):
    login: str
    password: str


@app.post("/api/users/fetch-ad-mails")
def api_fetch_ad_mails(body: FetchMailsIn, request: Request, db: Session = Depends(get_db),
                       user: User = Depends(require_super)):
    """對最新快照的負責人清單，向 AD 以顯示名搜 mail，補進對應帳號（沒有帳號就建立）。"""
    names = query.owners(db)
    if not names:
        return {"ok": False, "message": "尚無負責人（請先匯入）"}
    cfg = appsettings.get_ad_config(db)
    res = ad.fetch_mails_by_names(cfg, body.login, body.password, names)
    if not res.get("ok"):
        raise HTTPException(status_code=400, detail=res.get("error") or "AD 查詢失敗")
    found = res.get("found") or {}
    updated, created = 0, 0
    for name, mail in found.items():
        u = db.execute(select(User).where(User.display_name == name)).scalars().first()
        if u is None:
            db.add(User(username="mail:" + name, password_hash=None, display_name=name,
                        email=mail, role=config.ROLE_USER, is_active=True))
            created += 1
        elif (u.email or "") != mail:
            u.email = mail
            updated += 1
    db.commit()
    _audit_after_commit(db, username=getattr(user, "username", None), action="fetch_ad_mails",
                       detail="names=%d found=%d updated=%d created=%d" % (
                           len(names), len(found), updated, created), ip=_client_ip(request))
    return {"ok": True, "names": len(names), "found": len(found),
            "updated": updated, "created": created}


# ── 匯入 AD 名單（V2.111）：負責人從沒登入也收得到催辦信 ──
_S256 = Annotated[str, StringConstraints(max_length=256)]
# 欄位長度＝資料庫欄位大小（檢核 #16）
_S50 = Annotated[str, StringConstraints(max_length=50)]
_S100 = Annotated[str, StringConstraints(max_length=100)]
_S200 = Annotated[str, StringConstraints(max_length=200)]


class AdRowIn(BaseModel):
    """只收這 7 欄（＋列號）；其他欄位（電話／分機…）一律拒收。每欄最長 256 字。"""
    model_config = ConfigDict(extra="forbid")
    row_no: int | None = None
    employeeID: _S50 | int | float | None           # 數字＝xlsx 數字格式（開頭 0 可能已掉）→ 列錯誤，不猜
    DisplayName: _S200 | None
    mail: _S200 | None
    Enabled: _S256 | bool | None
    SamAccountName: _S100 | None = None
    department: _S256 | None = None
    manager: _S256 | None = None


class AdImportIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    file_name: _S256 | None = None
    sheet: _S256 | None = None
    columns: list[_S256]                 # 檔案標題列（檢查必要欄位）
    rows: list[AdRowIn]
    apply: bool = False                  # False＝預覽（不寫入）；True＝套用（要帶預覽的 token）
    confirm_disable: bool = False        # 名錄缺席人數超過上限時，管理者勾「確認停用」（綁進 token）
    confirm_identity: bool = False       # 手動／登入加入的人跟 AD 名單同員編但名字不同 → 勾「確認合併」
    file_time: _S50 | None = None        # 檔案修改時間（ISO；判斷手動／登入加入的人是不是比檔案新）
    token: _S256 | None = None


@app.post("/api/users/ad-import")
async def api_ad_import(request: Request, db: Session = Depends(get_db), user: User = Depends(require_super)):
    clen = request.headers.get("content-length")
    if clen and clen.isdigit() and int(clen) > config.UPLOAD_MAX_BYTES:
        raise HTTPException(status_code=413, detail="名單過大（上限 %d MB）" % (config.UPLOAD_MAX_BYTES // (1024 * 1024)))
    raw = await request.body()
    if len(raw) > config.UPLOAD_MAX_BYTES:
        raise HTTPException(status_code=413, detail="名單過大（上限 %d MB）" % (config.UPLOAD_MAX_BYTES // (1024 * 1024)))
    try:
        body = AdImportIn.model_validate_json(raw)
    except ValidationError as e:
        raise HTTPException(status_code=422, detail="名單格式不符：%s" % "；".join(
            "%s %s" % (".".join(str(x) for x in er.get("loc", ())), er.get("msg", "")) for er in e.errors()[:5]))
    cols = [c.strip() for c in body.columns]
    if len(set(c.lower() for c in cols)) != len(cols):
        raise HTTPException(status_code=400, detail="標題列有重複欄位")
    miss = [c for c in adimport.REQUIRED if c.lower() not in {x.lower() for x in cols}]
    if miss:
        raise HTTPException(status_code=400, detail="缺少必要欄位：" + "、".join(miss))
    if not body.rows:
        raise HTTPException(status_code=400, detail="名單是空的")
    rows = [r.model_dump() for r in body.rows]
    who = getattr(user, "username", None)
    try:
        ft = None
        if body.file_time:
            try:
                ft = dt.datetime.fromisoformat(body.file_time.replace("Z", "+00:00")).astimezone().replace(tzinfo=None)
            except ValueError:
                raise HTTPException(status_code=422, detail="檔案時間格式不符")
        rep = adimport.run_import(db, rows, body.file_name, who, apply=body.apply, token=body.token, sheet=body.sheet,
                                  confirm_disable=body.confirm_disable, confirm_identity=body.confirm_identity, file_time=ft)
    except adimport.ImportError_ as e:
        if str(e) == "STALE":
            raise HTTPException(status_code=409, detail="預覽之後名單或帳號資料有變動，請重新預覽再套用")
        raise HTTPException(status_code=400, detail=str(e))
    if body.apply:   # 預覽只讀（P21）：暫停角色只在套用後做
        _audit_after_commit(db, username=who, action="ad_import", detail=adimport.summary_text(rep), ip=_client_ip(request))
        _check_role_changes(db)
    return rep


@app.get("/api/users/ad-import/last")
def api_ad_import_last(db: Session = Depends(get_db), user: User = Depends(require_super)):
    h = adimport.history(db)
    return {"report": h[-1] if h else None,
            "history": [{"batch_id": r.get("batch_id"), "at": r.get("at"), "by": r.get("by"), "file": r.get("file"),
                         "rows_hash": r.get("rows_hash")} for r in h]}


class AdPickIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: _S256
    employee_id: _S256
    batch_id: int | None = None


@app.post("/api/users/ad-import/confirm")
def api_ad_import_confirm(body: AdPickIn, request: Request, db: Session = Depends(get_db),
                          user: User = Depends(require_super)):
    """同名待確認／部門不符／身分衝突：管理者指定是哪一位員編（記誰、何時；之後再匯入只認這個員編）。"""
    who = getattr(user, "username", None)
    try:
        res = adimport.confirm_pick(db, body.name, body.employee_id, body.batch_id, who)
    except adimport.ImportError_ as e:
        raise HTTPException(status_code=400, detail=str(e))
    _check_role_changes(db)
    _audit_after_commit(db, username=who, action="ad_import_pick", target="owner:%s" % body.name[:80],
                       detail="employee_id=%s batch=%s %s" % (body.employee_id, body.batch_id, res["action"]),
                       ip=_client_ip(request))
    return res


# ── 員工名錄／群組信箱（V2.113）──
def _is_super(user) -> bool:
    return config.canon_role(getattr(user, "role", "") or "") == config.ROLE_SUPER


@app.get("/api/directory/status")
def api_directory_status(db: Session = Depends(get_db), user: User = Depends(require_view)):
    return directory.status(db, is_super=_is_super(user) and not isinstance(user, _AnonUser))


_SEARCH_HITS: dict = {}
SEARCH_RATE = 30   # 每人每分鐘


@app.get("/api/directory/search")
def api_directory_search(q: str = "", db: Session = Depends(get_db), user: User = Depends(require_real_user)):
    """負責人挑選：最多 20 筆；至少 2 個字；只有啟用的人與群組；非最高管理員員編只露末 4 碼；不給信箱。
    每人每分鐘 30 次；不記錄搜尋字。"""
    import time
    now = time.monotonic()
    hits = [t for t in _SEARCH_HITS.get(user.username, []) if now - t < 60]
    if len(hits) >= SEARCH_RATE:
        raise HTTPException(status_code=429, detail="搜尋太頻繁，請稍候再試")
    hits.append(now)
    _SEARCH_HITS[user.username] = hits
    return {"items": directory.search(db, q[:100], _is_super(user))}


@app.get("/api/directory/departments")
def api_directory_departments(db: Session = Depends(get_db), user: User = Depends(require_view)):
    return {"items": directory.departments(db), "active": directory.active(db)}


@app.get("/api/directory")
def api_directory_list(db: Session = Depends(get_db), user: User = Depends(require_real_super)):
    return {"items": directory.listing(db)}


class GroupIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: int | None = None
    name: _S100
    email: _S200
    department: _S200 | None = None
    enabled: bool = True


@app.post("/api/directory/groups")
def api_directory_group_save(body: GroupIn, request: Request, db: Session = Depends(get_db),
                             user: User = Depends(require_real_super)):
    from sqlalchemy.exc import IntegrityError
    try:
        g = directory.save_group(db, body.id, body.name, body.email, body.department, body.enabled, dt.datetime.now())
    except ValueError as e:
        db.rollback()
        raise HTTPException(status_code=400, detail=str(e))
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=400, detail="群組名稱重複")
    security.log_audit(db, username=getattr(user, "username", None), action="directory_group_save",
                       target="group:%s" % g.chinese_name, detail="email=%s dept=%s enabled=%s" % (g.email, g.department, g.enabled),
                       ip=_client_ip(request))
    return {"id": g.id, "name": g.chinese_name, "email": g.email, "department": g.department, "enabled": g.enabled}


class PersonIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: int | None = None
    name: _S100
    employee_id: _S50
    department: _S200
    email: _S200
    enabled: bool = True
    confirm_same_name: bool = False   # 既有同名在職者時，要明確確認（存檔後這個名字的催辦轉部門窗口）


@app.post("/api/directory/persons")
def api_directory_person_save(body: PersonIn, request: Request, db: Session = Depends(get_db),
                              user: User = Depends(require_real_super)):
    """手動新增／編輯名錄人員（V2.114；新進同仁還沒進 AD 匯出檔時用）。只有實際登入的最高管理員。"""
    from sqlalchemy.exc import IntegrityError
    try:
        before = None
        if body.id:
            from .models import DirectoryEntry as _DE
            _o = db.get(_DE, body.id)
            before = None if _o is None else {"name": _o.chinese_name, "department": _o.department, "email": _o.email,
                                              "enabled": _o.enabled}
        e = directory.save_manual_person(db, body.id, body.name, body.employee_id, body.department, body.email,
                                         body.enabled, dt.datetime.now(), confirm_same_name=body.confirm_same_name)
    except directory.SameNameError as ex:
        db.rollback()
        raise HTTPException(status_code=409, detail=str(ex))
    except ValueError as ex:
        db.rollback()
        raise HTTPException(status_code=400, detail=str(ex))
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=400, detail="員編已存在")
    security.log_audit(db, username=user.username, action="directory_person_save", target="person:%s" % e.employee_id,
                       detail="%s before=%s after=%s" % ("edit" if body.id else "add", before, {
                           "name": e.chinese_name, "department": e.department, "email": e.email, "enabled": e.enabled}),
                       ip=_client_ip(request))
    out = {"id": e.id, "name": e.chinese_name, "employee_id": e.employee_id, "department": e.department,
           "email": e.email, "enabled": e.enabled, "source": e.source}
    _check_role_changes(db)
    return out


@app.delete("/api/directory/groups/{gid}")
def api_directory_group_delete(gid: int, request: Request, db: Session = Depends(get_db),
                               user: User = Depends(require_real_super)):
    from .models import DirectoryEntry
    g = db.get(DirectoryEntry, gid)
    if g is None or g.kind != directory.KIND_GROUP:
        raise HTTPException(status_code=404, detail="群組不存在")
    name = g.chinese_name
    db.delete(g)   # 跟稽核同一個 commit
    security.log_audit(db, username=getattr(user, "username", None), action="directory_group_delete",
                       target="group:%s" % name, ip=_client_ip(request))
    return {"deleted": True}


# ── #8 每週部門週報：本人開關 + 排程手動試跑 ──
class MyWeeklyIn(BaseModel):
    enabled: bool


@app.post("/api/my-weekly")
def api_set_my_weekly(body: MyWeeklyIn, request: Request, db: Session = Depends(get_db),
                      user: User = Depends(require_login)):
    """部門窗口自行開/關『每週一自動收部門週報』。"""
    if body.enabled and not access.perm_for(db, user).can_send:
        raise HTTPException(status_code=403, detail="只有部門窗口或最高管理員可以開啟部門週報")
    u = db.get(User, user.id)
    if u is None:
        raise HTTPException(status_code=404, detail="帳號不存在")
    u.weekly_report = bool(body.enabled)
    db.commit()
    _audit_after_commit(db, username=u.username, action="set_my_weekly",
                       detail="weekly=%s" % u.weekly_report, ip=_client_ip(request))
    return {"weekly_report": bool(u.weekly_report)}


class SendWeeklyIn(BaseModel):
    request_id: Annotated[str, StringConstraints(max_length=64)] | None = None
    expected_last_run_id: int | None = None


@app.post("/api/send-weekly")
def api_send_weekly(request: Request, body: SendWeeklyIn | None = None, only: str | None = None,
                    db: Session = Depends(get_db), user: User = Depends(require_super)):
    """手動寄一次舊版部門週報（給有開「每週週報」的人）。only＝逗號分隔員編，只寄這些人。
    註：伺服器上從來沒有 cron 跑這支（2026-10-27 查證）；每週自動寄信改由 automail 排程負責。"""
    old_page = _need_reload(body)
    if old_page is not None:
        return old_page
    hooks = _send_hooks(request)
    cfg = appsettings.get_email_config(db)
    names = [x for x in (only or "").split(",") if x.strip()] or None
    username = getattr(user, "username", None)     # 寄送中會 rollback，先取出
    try:
        summary = mailer.send_weekly(db, cfg, only_usernames=names, request_id=body.request_id,
                                     expected_last_run_id=body.expected_last_run_id, hooks=hooks,
                                     by_user=username or "")
    except automail.RunRefused as e:
        return JSONResponse(status_code=409, content=e.body)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except OperationalError:
        _audit_sent_but_busy(db, request, username, "send_weekly", "only=%d" % len(names or []))
        raise
    if summary["replayed"]:
        return summary
    missed = _audit_after_commit(db, swallow_all=True, username=username, action="send_weekly",
                       detail="sent=%d skipped=%d failed=%d" % (
                           summary["sent"], summary["skipped"], summary["failed"]) + _partial_note(summary),
                       ip=_client_ip(request))
    summary["record_pending"] = missed   # 只代表「操作紀錄沒寫入」
    return summary


# ── 寄送輪查詢（P18；只讀，不取鎖、不對帳）──
@app.get("/api/send-weekly/status")
def api_send_weekly_status(db: Session = Depends(get_db), user: User = Depends(require_super)):
    """最近一輪週報（給 expected_last_run_id 用）。沒寄過兩欄都是 null。"""
    rid = mailer.last_run_id(db, "weekly")
    run = automail._run_row(db, rid) if rid else None
    return {"last_run_id": rid, "run": mailer.run_view(db, run, dt.datetime.now()) if run is not None else None}


@app.get("/api/mail-runs")
def api_mail_runs(db: Session = Depends(get_db), user: User = Depends(require_write_role)):
    """最高管理員看全部；部門窗口只看催辦：本部門有明細，全部門輪只有筆數。"""
    viewer = _mail_viewer(user, db)
    return {"items": mailer.recent_runs(db, dt.datetime.now(), viewer)}


@app.get("/api/mail-runs/by-request/{request_id}")
def api_mail_run_by_request(request_id: str, db: Session = Depends(get_db),
                            user: User = Depends(require_write_role)):
    """用請求識別碼查結果（網路中斷後）。只回本人送出的。"""
    viewer = _mail_viewer(user, db)
    run = db.execute(select(MailRun.__table__).where(
        MailRun.request_id == request_id,
        MailRun.by_user == (getattr(user, "username", None) or "")[:100])).one_or_none()
    out = mailer.visible_run(db, run, dt.datetime.now(), viewer) if run is not None else None
    if out is None:
        raise HTTPException(status_code=404, detail="查無這次寄送")
    return out


@app.get("/api/mail-runs/{run_id}")
def api_mail_run(run_id: int, db: Session = Depends(get_db), user: User = Depends(require_write_role)):
    viewer = _mail_viewer(user, db)
    run = automail._run_row(db, run_id)
    out = mailer.visible_run(db, run, dt.datetime.now(), viewer, detail=True) if run is not None else None
    if out is None:
        raise HTTPException(status_code=404, detail="查無這次寄送")
    return out


# ── 每週自動寄信排程（Super Admin；2026-10-27）──
def _auto_mail_view(db: Session, user) -> dict:
    now = dt.datetime.now()
    cfg = automail.get_settings(db)
    ecfg = appsettings.get_email_config(db)
    week = automail.iso_week(now.date())
    return {
        "settings": dict(cfg, departments=[dict(d, windows=directory.windows_view(db, d.get("windows")),
                                                cc_people=directory.windows_view(db, d.get("cc_people")),
                                                escalate_people=directory.windows_view(db, d.get("escalate_people")))
                                           if isinstance(d, dict) else d for d in cfg.get("departments") or []]),
        "state": automail.state_view(db, now),
        "last_run_id": automail.last_auto_run_id(db),
        "this_week_stale": automail.this_week_stale(db, now),
        "server_now": now.isoformat(timespec="seconds"),
        "server_tz": now.astimezone().strftime("UTC%z"),
        "current_week": week, "this_week_status": automail.claim_status(db, week),
        "next_run": automail.next_run(db, cfg, now),
        "departments": query.departments(db),
        "email_ready": {"enabled": bool(ecfg.get("enabled")),
                        "configured": bool((ecfg.get("smtp_host") or "").strip()),
                        "from_default": (ecfg.get("from_default") or "").strip()},
        "my_email": (getattr(user, "email", None) or "").strip(),
        "alerts": automail.alert_banner(db, now),   # 紅色橫幅（V2.109，唯讀）
    }


@app.get("/api/auto-mail")
def api_auto_mail_get(db: Session = Depends(get_db), user: User = Depends(require_super)):
    return _auto_mail_view(db, user)


@app.get("/api/auto-mail/alerts")
def api_auto_mail_alerts(db: Session = Depends(get_db), user: User = Depends(require_super)):
    """Super Admin 登入後畫面頂端紅色橫幅：本週自動寄信沒完成、或告警信寄不出（V2.109）。
    唯讀：不寄信；漏寄偵測與告警寄送都在背景排程裡做。"""
    return {"items": automail.alert_banner(db, dt.datetime.now())}


class WindowIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    employee_id: Annotated[str, StringConstraints(max_length=50)] | None = None   # 既有窗口
    dir_id: int | None = None                                                   # 新挑的名錄列
    name: _S100 | None = None


@app.put("/api/auto-mail")
def api_auto_mail_put(body: dict, request: Request, db: Session = Depends(get_db),
                      user: User = Depends(require_super)):
    # 部門窗口（收件人）設定：要真的登入的最高管理員；型別與長度檢查（每部門最多 20 位）
    # V2.115：CC、升級副本（主管）也可從名錄挑（cc_people／escalate_people，同窗口格式）
    deps_in = (body or {}).get("departments")
    if deps_in is not None and not isinstance(deps_in, list):
        raise HTTPException(status_code=422, detail="部門設定格式不符")
    _saved = {x.get("department"): x for x in (automail.get_settings(db).get("departments") or []) if isinstance(x, dict)}

    def _same(fk, dep, ws) -> bool:   # 名單沒變（只有既有員編、跟存檔一致）就不算「設定名單」
        old = [w.get("employee_id") for w in ((_saved.get(dep) or {}).get(fk) or []) if isinstance(w, dict)]
        return (isinstance(ws, list) and all(isinstance(w, dict) and "dir_id" not in w for w in ws)
                and [w.get("employee_id") for w in ws] == old)
    for d in deps_in or []:
        for fk, lbl in (("windows", "部門窗口"), ("cc_people", "CC"), ("escalate_people", "升級副本")):
            if not (isinstance(d, dict) and fk in d):
                continue
            if isinstance(user, _AnonUser) and not _same(fk, d.get("department"), d.get(fk)):
                raise HTTPException(status_code=401, detail="設定%s需實際登入" % lbl)
            ws = d.get(fk)
            if not isinstance(ws, list) or len(ws) > 20:
                raise HTTPException(status_code=422, detail="%s格式不符（最多 20 位）" % lbl)
            try:
                d[fk] = [WindowIn.model_validate(w).model_dump(exclude_none=True) for w in ws]
            except ValidationError:
                raise HTTPException(status_code=422, detail="%s格式不符" % lbl)
    try:
        cfg = automail.save_settings(db, body or {})
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    _audit_after_commit(db, username=getattr(user, "username", None), action="auto_mail_settings",
                       detail="enabled=%s weekday=%d %s～%s 催辦%d天 升級%d天 告警收件人%d 測試模式=%s 部門=%s" % (
                           cfg["enabled"], cfg["weekday"], cfg["time"], cfg["catchup_until"],
                           cfg["dunning_days"], cfg["escalate_days"], len(cfg["alert_recipients"]), cfg["test_mode"],
                           ",".join(d["department"] for d in cfg["departments"] if d["enabled"]) or "（無）")
                       + " 名單=" + ";".join("%s:窗口%s/CC:%s+%s/主管%s+%s" % (
                           d["department"], ",".join(w.get("employee_id", "") for w in d.get("windows") or []),
                           ",".join(w.get("employee_id", "") for w in d.get("cc_people") or []), len(d.get("cc") or []),
                           ",".join(w.get("employee_id", "") for w in d.get("escalate_people") or []), len(d.get("escalate_cc") or []))
                           for d in cfg["departments"]),
                       ip=_client_ip(request))
    return _auto_mail_view(db, user)


class AutoMailEscalateIn(BaseModel):
    enabled: bool
    confirm: bool = False


@app.post("/api/auto-mail/escalate")
def api_auto_mail_escalate(body: AutoMailEscalateIn, request: Request, db: Session = Depends(get_db),
                           user: User = Depends(require_super)):
    """「啟用主管副本」總開關（V2.109）：預設關；要明確確認才改，並記稽核。一般「儲存設定」改不到這個開關。"""
    if not body.confirm:
        raise HTTPException(status_code=400, detail="請確認後再變更（confirm）")
    before = automail.get_settings(db).get("escalate_enabled")
    automail.set_escalate_enabled(db, body.enabled)
    _audit_after_commit(db, username=getattr(user, "username", None), action="auto_mail_escalate",
                       detail="啟用主管副本：%s → %s" % ("開" if before else "關", "開" if body.enabled else "關"),
                       ip=_client_ip(request))
    return _auto_mail_view(db, user)


class AutoMailDeptsIn(BaseModel):
    departments: list[str] | None = None   # 不給＝設定裡勾選的全部部門


@app.post("/api/auto-mail/preview")
def api_auto_mail_preview(body: AutoMailDeptsIn | None = None, db: Session = Depends(get_db),
                          user: User = Depends(require_super)):
    """誰會收到什麼（不寄）：每封的部門、種類、收件人、CC、筆數、內容。"""
    return automail.preview(db, dt.datetime.now(), departments=(body.departments if body else None))


class AutoMailTestIn(BaseModel):
    to: str | list[str] | None = None      # 測試收件人（可多個，逗號／換行分隔）；不給＝登入者本人信箱
    department: str | None = None          # 範例測試用：哪個部門
    departments: list[str] | None = None   # 完整測試用：只測這些部門（不給＝設定勾選的全部）


def _test_addresses(body: AutoMailTestIn, user) -> list[str]:
    addrs = automail.split_emails(body.to)
    if not addrs:
        em = (getattr(user, "email", None) or "").strip()
        addrs = [em] if em else []
    if not addrs:
        raise HTTPException(status_code=400, detail="請填測試收件信箱")
    try:
        return automail.check_emails(addrs, "測試收件")
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/api/auto-mail/test")
def api_auto_mail_test(body: AutoMailTestIn, request: Request, db: Session = Depends(get_db),
                       user: User = Depends(require_super)):
    """範例測試：選一個部門，盤點週報＋催辦信各一封，只寄給測試信箱，主旨加 [測試]。"""
    addrs = _test_addresses(body, user)
    dept = (body.department or "").strip()
    if dept not in query.departments(db):
        raise HTTPException(status_code=400, detail="請選擇部門")
    s = automail.sample_test(db, dt.datetime.now(), getattr(user, "username", None) or "", addrs, dept,
                             hooks=_send_hooks(request))
    missed = _audit_after_commit(db, swallow_all=True, username=getattr(user, "username", None), action="auto_mail_test",
                       detail="dept=%s to=%s sent=%d failed=%d %s" % (dept, ",".join(addrs), s["sent"], s["failed"],
                                                                     s.get("error") or "") + _partial_note(s),
                       ip=_client_ip(request))
    s["record_pending"] = missed   # 只代表「操作紀錄沒寫入」
    return s


@app.post("/api/auto-mail/test-run")
def api_auto_mail_test_run(body: AutoMailTestIn, request: Request, db: Session = Depends(get_db),
                           user: User = Depends(require_super)):
    """完整測試寄送：跟正式一樣的每一封，全部改寄測試信箱。不佔用本週（週一正式寄送照常）。"""
    addrs = _test_addresses(body, user)
    s = automail.test_run(db, dt.datetime.now(), getattr(user, "username", None) or "", addrs,
                          departments=body.departments, hooks=_send_hooks(request))
    missed = _audit_after_commit(db, swallow_all=True, username=getattr(user, "username", None), action="auto_mail_test_run",
                       detail="to=%s sent=%d failed=%d skipped=%d %s" % (
                           ",".join(addrs), s["sent"], s["failed"], s["skipped"], s.get("error") or "") + _partial_note(s),
                       ip=_client_ip(request))
    s["record_pending"] = missed   # 只代表「操作紀錄沒寫入」
    return s


class AutoMailRunIn(BaseModel):
    confirm: bool = False
    force: bool = False
    request_id: Annotated[str, StringConstraints(max_length=64)] | None = None   # 缺→400（舊網頁快取），不回 422
    expected_last_run_id: int | None = None                                     # 欄位必須出現；沒寄過給 null


@app.post("/api/auto-mail/run-now")
def api_auto_mail_run_now(body: AutoMailRunIn, request: Request, db: Session = Depends(get_db),
                          user: User = Depends(require_super)):
    """立即寄出一次（正式）。需 confirm；會佔用本週（排程本週就不再寄），本週已寄過要 force。"""
    if not body.confirm:
        raise HTTPException(status_code=400, detail="請確認後再寄出（confirm）")
    if not body.request_id or "expected_last_run_id" not in body.model_fields_set:
        return JSONResponse(status_code=400, content={"detail": "請重新整理網頁", "code": "need_reload"})
    try:
        s = automail.run_now(db, dt.datetime.now(), getattr(user, "username", None) or "", force=body.force,
                             request_id=body.request_id, expected_last_run_id=body.expected_last_run_id,
                             hooks=_send_hooks(request))
    except automail.RunRefused as e:
        return JSONResponse(status_code=409, content=e.body)
    except ValueError as e:
        raise HTTPException(status_code=409, detail=str(e))
    if s["replayed"]:   # 同一個請求重送：沒有再寄，不重複記操作紀錄
        return s
    missed = _audit_after_commit(db, swallow_all=True, username=getattr(user, "username", None), action="auto_mail_run_now",
                       detail="%sforce=%s sent=%d failed=%d skipped=%d %s" % (
                           "[測試模式] " if s["record"]["test_mode"] else "", body.force,
                           s["sent"], s["failed"], s["skipped"], s.get("error") or "") + _partial_note(s),
                       ip=_client_ip(request))
    s["record_pending"] = missed   # 只代表「操作紀錄沒寫入」
    return s


class AutoMailPauseIn(BaseModel):
    week: str | None = None   # 不給＝本週；""＝取消暫停


@app.post("/api/auto-mail/pause-week")
def api_auto_mail_pause(body: AutoMailPauseIn, request: Request, db: Session = Depends(get_db),
                        user: User = Depends(require_super)):
    wk = automail.iso_week(dt.date.today()) if body.week is None else body.week.strip()
    try:
        automail.save_settings(db, {"paused_week": wk})
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    _audit_after_commit(db, username=getattr(user, "username", None), action="auto_mail_pause",
                       detail="paused_week=%s" % (wk or "（取消）"), ip=_client_ip(request))
    return _auto_mail_view(db, user)


class LocalUserIn(BaseModel):
    username: str
    password: str
    role: str = config.ROLE_USER
    display_name: str | None = None
    department: str | None = None
    note: str | None = None
    approval_no: str | None = None   # 指派弱點管理員要核准單號＋原因
    reason: str | None = None


@app.post("/api/users/local")
def api_create_local_user(body: LocalUserIn, request: Request, db: Session = Depends(get_db),
                          user: User = Depends(require_super)):
    """Super Admin 建立／重設一個『本地帳號』（有密碼，供測試不同角色；AD 啟用時也能登入）。
    已存在同員編＝更新其密碼／角色／部門（冪等）。"""
    uname = (body.username or "").strip()
    if not uname:
        raise HTTPException(status_code=400, detail="請填帳號")
    if not body.password or len(body.password) < 4:
        raise HTTPException(status_code=400, detail="密碼至少 4 碼")
    role = body.role if body.role in (config.ROLE_SUPER, config.ROLE_DEPT_ADMIN, config.ROLE_USER) else config.ROLE_USER
    pw_hash = security.hash_password(body.password)   # 較慢，在拿寫入鎖之前算好
    _lock_admins(db, user)
    u = db.execute(select(User).where(User.username == uname)).scalars().first()
    created = u is None
    if u is None:
        u = User(username=uname, is_active=True, role=config.ROLE_USER)
        db.add(u)
    before_role = config.canon_role(u.role)
    u.password_hash = pw_hash
    u.is_active = True
    if body.display_name is not None:
        u.display_name = body.display_name.strip() or uname
    elif created and not u.display_name:
        u.display_name = uname
    if body.department is not None:
        new_dept = deptmap.clean(body.department) or None
        moved = not created and role == before_role and new_dept != (u.department or None) \
            and _move_window(db, user, u, new_dept, _client_ip(request))
        if not moved:
            u.department = new_dept
            u.department_source = deptmap.SRC_MANUAL if u.department else None
    if body.note is not None:
        u.note = body.note.strip() or None
    if role != before_role:
        # 原本就有指派紀錄的角色（管理員／窗口）一律走撤銷：鎖、最後一位管理員保護、紀錄標撤銷
        if role == config.ROLE_DEPT_ADMIN and not u.department and before_role not in roles.GRANTABLE:
            u.role = role
        else:
            _role_change(db, lambda: _switch_role(db, user, u, before_role, role, body.approval_no,
                                                  body.reason, _client_ip(request)))
    db.commit()
    _audit_after_commit(db, username=getattr(user, "username", None), action="local_user",
                       target=f"user:{uname}", detail=f"{'create' if created else 'update'} role={role}",
                       ip=_client_ip(request))
    return {"id": u.id, "username": u.username, "role": config.canon_role(u.role),
            "display_name": u.display_name, "department": u.department, "created": created}


class SeedTestIn(BaseModel):
    password: str
    approval_no: str | None = None   # 會建出一個弱點管理員 → 要核准單號＋原因
    reason: str | None = None


@app.post("/api/users/seed-test")
def api_seed_test_users(body: SeedTestIn, request: Request, db: Session = Depends(get_db),
                        user: User = Depends(require_super)):
    """一鍵建三個測試帳號：已存在就『略過、不覆蓋』，只建缺的。回每個帳號狀態。"""
    if not body.password or len(body.password) < 4:
        raise HTTPException(status_code=400, detail="密碼至少 4 碼")
    defs = [("superadmin", config.ROLE_SUPER, "本地最高管理員"),
            ("admin", config.ROLE_DEPT_ADMIN, "本地部門窗口"),
            ("user", config.ROLE_USER, "本地一般使用者")]
    out, created = [], 0
    for uname, role, disp in defs:
        u = db.execute(select(User).where(User.username == uname)).scalars().first()
        if u is not None:
            out.append({"username": uname, "status": "exists"})
            continue
        nu = User(username=uname, display_name=disp, role=config.ROLE_USER, is_active=True,
                  password_hash=security.hash_password(body.password))
        db.add(nu)
        db.flush()
        if role == config.ROLE_SUPER:
            _role_change_nocommit(db, lambda: roles.grant(db, user.username, nu, role, None, body.approval_no,
                                                          body.reason, _client_ip(request)))
        else:
            nu.role = role
        created += 1
        out.append({"username": uname, "status": "created"})
    if created:
        db.commit()
        _audit_after_commit(db, username=getattr(user, "username", None), action="seed_test_users",
                           detail="created=%d" % created, ip=_client_ip(request))
    return {"created": created, "accounts": out}


@app.delete("/api/users/{user_id}")
def api_delete_user(user_id: int, request: Request, db: Session = Depends(get_db),
                    user: User = Depends(require_super)):
    """刪除帳號（Super Admin）。防呆：不能刪自己、不能刪最後一個啟用中的 Super Admin。
    AD 帳號刪掉後，該員下次登入會重新自動建立（回到預設一般角色）。
    在 AD 設定 Super Admin 清單裡的帳號不能刪：角色紀錄會跟著刪掉，下次 AD 登入查無紀錄就自己升回管理員。"""
    _lock_admins(db, user)
    u = db.get(User, user_id)
    if u is None:
        raise HTTPException(status_code=404, detail="帳號不存在")
    if getattr(user, "id", None) == u.id:
        raise HTTPException(status_code=400, detail="不能刪除你自己正在使用的帳號")
    listed = {str(x).strip().casefold() for x in appsettings.get_ad_config(db).get("super_admins") or []} - {""}
    if listed & {(u.username or "").strip().casefold(), (u.employee_id or "").strip().casefold()}:
        raise HTTPException(status_code=400, detail="此帳號在 AD 設定的 Super Admin 清單內，請先從清單移除再刪除")
    if roles.is_last_admin(db, u):
        raise HTTPException(status_code=400, detail="這是最後一個 Super Admin，不能刪除（否則沒人能管理）")
    uname = u.username
    from .models import RoleGrant
    for g in db.execute(select(RoleGrant).where(RoleGrant.user_id == u.id)).scalars().all():
        g.status, g.revoked_by, g.revoked_at = "revoked", user.username, dt.datetime.now()
    db.flush()
    db.delete(u)   # UserSession、role_grant 以 FK ondelete=CASCADE 連帶清除（指派歷程留在操作紀錄）
    db.commit()
    _audit_after_commit(db, username=getattr(user, "username", None), action="delete_user",
                       target=f"user:{uname}", ip=_client_ip(request))
    return {"deleted": True, "username": uname}


def _log_export(db: Session, user, request: Request, kind: str, condition: str, count: int) -> None:
    """匯出與列印都留紀錄：誰、何時、什麼條件、幾筆（W23）。"""
    _audit_after_commit(db, username=getattr(user, "username", None), action="export",
                        detail="%s count=%d %s" % (kind, count, names.collapse(condition)[:200]), ip=_client_ip(request))


class ExportLogIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: str
    condition: str | None = None
    count: int = 0


@app.post("/api/export/log")
def api_export_log(body: ExportLogIn, request: Request, db: Session = Depends(get_db),
                   user: User = Depends(require_view)):
    """畫面端產生的 CSV／列印：由前端回報留紀錄（筆數是畫面回報值）。"""
    if body.kind not in ("csv", "print"):
        raise HTTPException(status_code=400, detail="未知類型")
    _log_export(db, user, request, body.kind, body.condition or "", max(0, body.count))
    return {"ok": True}


@app.get("/api/export")
def api_export(request: Request, batch_id: int | None = None, department: str | None = None,
               db: Session = Depends(get_db), user: User = Depends(require_view)):
    """原封匯出 xlsx：欄位與來源 1:1，缺值標『無原始資料』，另附管理摘要頁。可依部門篩選。
    只含看得到的範圍；一般使用者不能整份匯出（W23）。"""
    if not (_open_mode(db) or access.perm_for(db, user).can_export_all):
        raise HTTPException(status_code=403, detail="權限不足：一般使用者不能整份匯出")
    wb, filename = export.build_workbook(db, batch_id=batch_id, department=department)
    data = export.to_bytes(wb)
    disp = f"attachment; filename*=UTF-8''{quote(filename)}"
    q = db.execute(select(func.count(Finding.id)).where(Finding.batch_id == (batch_id or batchedit.latest_batch_id(db)))) \
        if not department or department == "全部" else db.execute(select(func.count(Finding.id)).where(
            Finding.batch_id == (batch_id or batchedit.latest_batch_id(db)), Finding.department == department))
    total = q.scalar() or 0
    if query.VIEW_SCOPE.get() is not None:
        rows_ = db.execute(select(Finding).where(Finding.batch_id == (batch_id or batchedit.latest_batch_id(db)))).scalars().all()
        total = sum(1 for f in export.visible_rows(db, batch_id or batchedit.latest_batch_id(db), rows_) if (not department or department in ("全部", f.department)))
    _log_export(db, user, request, "xlsx", "batch=%s department=%s" % (batch_id or "最新", department or "全部"), total)
    return Response(
        content=data,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": disp},
    )


class ExportRowsIn(BaseModel):
    ids: list[int]
    title: str | None = None


@app.post("/api/export/rows")
def api_export_rows(body: ExportRowsIn, request: Request, db: Session = Depends(get_db), user: User = Depends(require_view)):
    """清單完整匯出（xlsx）：原檔欄序、日期／數字型別還原、不換行，承辦欄接在最後，可整段貼回原 Excel。"""
    if not body.ids:
        raise HTTPException(status_code=400, detail="沒有要匯出的資料")
    if len(body.ids) > 20000:
        raise HTTPException(status_code=400, detail="一次最多 20000 筆")
    found = db.execute(select(Finding).where(Finding.id.in_(body.ids))).scalars().all()
    ok, history = True, set()   # history＝只給當批內容的舊列（現行承辦欄清空）
    if query.VIEW_SCOPE.get() is not None:
        lb = batchedit.latest_batch_id(db)
        latest = _latest_rows(db)
        changes.load_ownership(db)
        for f in found:
            if f.batch_id == lb:   # 現行的列：同身分每一列都要看得到
                ok = ok and query._in_view(f) and _can_read(user, latest.get(cases.key_str(f)), db)
                continue
            # 舊批的列：跟比較畫面同一套；一般使用者沒有比較畫面，舊列可能已是別人的，一律不給（W80）
            got = None if getattr(request.state, "personal_only", False) else changes.old_row_access(f)
            ok = ok and got is not None
            if got == "history":
                history.add(f.id)
    if not ok:   # 混到看不到的列＝整批擋下（W23）
        raise HTTPException(status_code=403, detail="權限不足：清單裡有你看不到範圍的弱點，不能匯出")
    allowed = {f.id for f in found}
    info = {}
    rb = query._row_builder(db, dt.date.today())
    for f in db.execute(select(Finding).where(Finding.id.in_(list(allowed)))).scalars().all():
        if f.id in history:
            prog = changes.snap_progress_of(db, f.batch_id, f)
            info[f.id] = {"progress": logic.progress_display(prog) or None}
            continue
        d = rb(f)
        info[f.id] = {"progress": logic.progress_display(d["progress"]) or None,
                      "progress_state": d["progress_state"], "target_date": d["target_date"], "track_note": d["track_note"]}
    wb, filename = export.build_rows_workbook(db, [i for i in body.ids if i in allowed], info)
    if body.title:
        import re as _re
        filename = _re.sub(r'[\\/:*?"<>|]', "_", body.title)[:80] + ".xlsx"
    disp = f"attachment; filename*=UTF-8''{quote(filename)}"
    _log_export(db, user, request, "xlsx-rows", "勾選清單", len(allowed))
    return Response(content=export.to_bytes(wb),
                    media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": disp})


# ── Bug 回報與許願池（W22）：一定要實際登入（要記是誰提的）；管理員＝super_admin。不寄信 ──
from . import feedback


class FeedbackIn(BaseModel):
    kind: str
    title: str
    body: str | None = None
    page: str | None = None
    app_version: str | None = None
    browser: str | None = None
    confidential: bool = False


class FeedbackCommentIn(BaseModel):
    body: str


class FeedbackVoteIn(BaseModel):
    vote: bool


class FeedbackHandleIn(BaseModel):
    status: str | None = None
    reply: str | None = None
    expected: str | None = None


def _fb_who(user) -> tuple:
    """(帳號, 顯示名, 是否管理員)。先取成一般值：之後 rollback 會讓 ORM 物件過期。"""
    return user.username, (user.display_name or user.username), _is_super(user)


def _fb_writer(user: User = Depends(require_real_user)) -> tuple:
    if config.DISABLE_WRITE:
        raise HTTPException(status_code=503, detail="寫入維護中（暫停）")
    return _fb_who(user)


@contextmanager
def _fb_errors():
    try:
        yield
    except LookupError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except feedback.Forbidden as e:
        raise HTTPException(status_code=403, detail=str(e))
    except feedback.Conflict as e:
        raise HTTPException(status_code=409, detail=str(e))


def _fb_write(db: Session, who: tuple, request: Request, fn, action: str = ""):
    """鎖內執行一次寫入；action 有給就同一個交易寫操作紀錄。fn 回傳 (結果, 紀錄對象, 紀錄說明)。"""
    db.rollback()
    with _fb_errors(), _one_write(db):
        batchedit.lock_for_write(db)
        db.expire_all()
        out, target, detail = fn()
        if action:
            security.log_audit(db, username=who[0], action=action, target=target, detail=detail,
                               ip=_client_ip(request))
        else:
            db.commit()
    return out


@app.get("/api/feedback")
def api_feedback_list(db: Session = Depends(get_db), user: User = Depends(require_real_user)):
    uname, _, admin = _fb_who(user)
    return {"items": feedback.listing(db, uname, admin), "me": uname, "admin": admin, "kinds": feedback.KINDS,
            "status_text": feedback.STATUS_TEXT, "settings": feedback.get_settings(db),
            "max_mb_limit": config.UPLOAD_MAX_BYTES // (1024 * 1024)}


@app.post("/api/feedback-settings")
def api_feedback_settings(body: dict, request: Request, db: Session = Depends(get_db),
                          who: tuple = Depends(_fb_writer)):
    if not who[2]:
        raise HTTPException(status_code=403, detail="需最高權限（Super Admin）")

    def run():
        cfg = feedback.set_settings(db, body or {})
        return cfg, "feedback:settings", " ".join("%s=%s" % kv for kv in cfg.items())
    return _fb_write(db, who, request, run, "feedback_settings")


@app.get("/api/feedback/{item_id}")
def api_feedback_detail(item_id: int, db: Session = Depends(get_db), user: User = Depends(require_real_user)):
    uname, _, admin = _fb_who(user)
    with _fb_errors():
        return feedback.detail(db, item_id, uname, admin)


@app.get("/api/feedback/{item_id}/votes")
def api_feedback_voters(item_id: int, db: Session = Depends(get_db), user: User = Depends(require_real_user)):
    uname, _, admin = _fb_who(user)
    with _fb_errors():
        return {"items": feedback.voters(db, item_id, uname, admin)}


@app.post("/api/feedback")
def api_feedback_create(body: FeedbackIn, request: Request, db: Session = Depends(get_db),
                        who: tuple = Depends(_fb_writer)):
    def run():
        it = feedback.create(db, who[0], who[1], body.model_dump())
        return feedback.detail(db, it.id, who[0], who[2]), "feedback:%d" % it.id, feedback.KINDS[it.kind]
    return _fb_write(db, who, request, run, "feedback_add")


@app.post("/api/feedback/{item_id}/images")
async def api_feedback_image_add(item_id: int, request: Request, name: str = "", db: Session = Depends(get_db),
                                 who: tuple = Depends(_fb_writer)):
    """一次一張：raw body＝圖檔位元組（同弱點附件的上傳方式，不靠 python-multipart）。"""
    clen = request.headers.get("content-length")
    if clen and clen.isdigit() and int(clen) > config.UPLOAD_MAX_BYTES:
        raise HTTPException(status_code=413, detail="檔案過大（上限 %d MB）" % (config.UPLOAD_MAX_BYTES // (1024 * 1024)))
    data = await request.body()

    def save():
        written: list = []

        def run():
            feedback.add_image(db, item_id, who[0], who[2], data, name, written)
            return feedback.detail(db, item_id, who[0], who[2]), "", ""
        try:
            return _fb_write(db, who, request, run)
        except Exception:
            for p in written:   # 沒寫進資料庫：清掉這次自己寫出的檔
                p.unlink(missing_ok=True)
            raise
    return await run_in_threadpool(save)


@app.get("/api/feedback/{item_id}/images/{position}")
def api_feedback_image(item_id: int, position: int, db: Session = Depends(get_db),
                       user: User = Depends(require_real_user)):
    uname, _, admin = _fb_who(user)
    with _fb_errors():
        path, mime = feedback.image_path(db, item_id, position, uname, admin)
    return FileResponse(str(path), media_type=mime, headers={
        "X-Content-Type-Options": "nosniff", "Cache-Control": "no-store",
        "Content-Security-Policy": "default-src 'none'; img-src 'self'; sandbox"})


@app.post("/api/feedback/{item_id}/comments")
def api_feedback_comment(item_id: int, body: FeedbackCommentIn, request: Request, db: Session = Depends(get_db),
                         who: tuple = Depends(_fb_writer)):
    def run():
        feedback.comment(db, item_id, who[0], who[1], who[2], body.body)
        return feedback.detail(db, item_id, who[0], who[2]), "", ""
    return _fb_write(db, who, request, run)


@app.post("/api/feedback/{item_id}/vote")
def api_feedback_vote(item_id: int, body: FeedbackVoteIn, request: Request, db: Session = Depends(get_db),
                      who: tuple = Depends(_fb_writer)):
    def run():
        feedback.vote(db, item_id, who[0], who[2], body.vote)
        return feedback.detail(db, item_id, who[0], who[2]), "", ""
    return _fb_write(db, who, request, run)


@app.post("/api/feedback/{item_id}/confidential")
def api_feedback_confidential(item_id: int, request: Request, db: Session = Depends(get_db),
                              who: tuple = Depends(_fb_writer)):
    def run():
        feedback.mark_confidential(db, item_id, who[0], who[2])
        return feedback.detail(db, item_id, who[0], who[2]), "feedback:%d" % item_id, "設為含機密畫面"
    return _fb_write(db, who, request, run, "feedback_confidential")


@app.put("/api/feedback/{item_id}")
def api_feedback_handle(item_id: int, body: FeedbackHandleIn, request: Request, db: Session = Depends(get_db),
                        who: tuple = Depends(_fb_writer)):
    def run():
        what = feedback.handle(db, item_id, who[0], who[2], body.status, body.reply, body.expected)
        return feedback.detail(db, item_id, who[0], who[2]), "feedback:%d" % item_id, what
    return _fb_write(db, who, request, run, "feedback_handle")


# 靜態前端掛在最後（/api/* 先比對到，其餘落到這裡）
if _FRONTEND.exists():
    app.mount("/", StaticFiles(directory=str(_FRONTEND), html=True), name="frontend")
