"""Bug 回報與許願池（W22／U4）。移植自 WEBITv3 意見回饋 2.088.0（feedback.py），改用本系統的 ORM 與附件目錄。

- 兩類：bug 回報、wish 許願。狀態：新／處理中／已修／不做；不做一定要寫理由，提出人看得到。
- 誰算管理員由呼叫端決定（main.py：super_admin）。一般登入者可提出、留言、+1。
- 「含機密畫面」：只有提出人與管理員看得到（含截圖），設了就不能改回公開。
- 截圖只收 PNG／JPG（看檔頭，不信副檔名），放附件目錄 config.UPLOAD_DIR，單檔不超過附件上限。
- 提出、留言、改狀態等進處理紀錄（+1／收回不記，目前是誰看投票人清單）；回報資料不刪。不寄信。這裡的函式都不 commit，由呼叫端決定交易。
"""
from __future__ import annotations

import datetime as dt
import re
import uuid

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from . import actors, appsettings, config
from .models import FeedbackComment, FeedbackEvent, FeedbackImage, FeedbackItem, FeedbackVote, User

KINDS = {"bug": "Bug 回報", "wish": "許願"}
STATUS_TEXT = {"new": "新", "doing": "處理中", "fixed": "已修", "wontfix": "不做"}
TRANSITIONS = {"new": ("doing", "fixed", "wontfix"), "doing": ("fixed", "wontfix"),
               "fixed": ("doing",), "wontfix": ("doing",)}
NEEDS_REASON = {"wontfix"}
ACTION_TEXT = {"created": "提出", "comment": "留言", "reply": "回覆",
               "image": "附上截圖", "confidential": "設為含機密畫面"}
_CTRL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")
_UPLOAD_MB = max(1, config.UPLOAD_MAX_BYTES // (1024 * 1024))

SETTING_KEY = "feedback"
# daily_limit＝每人每天「新增回報＋留言」合計（防灌爆資料庫）；max_pixels＝截圖寬、高上限（擋小檔大解析度的解壓炸彈）
DEFAULTS = {"enabled": True, "max_images": 5, "max_image_mb": min(5, _UPLOAD_MB), "total_mb": 1000,
            "daily_limit": 30, "max_pixels": 10000}
_RANGES = {"max_images": (0, 20), "max_image_mb": (1, _UPLOAD_MB), "total_mb": (10, 10000),
           "daily_limit": (1, 1000), "max_pixels": (100, 20000)}


class Forbidden(Exception):
    pass


class Conflict(Exception):
    pass


# ── 設定（畫面可調）──
def get_settings(db: Session) -> dict:
    cfg = dict(DEFAULTS)
    saved = appsettings.get_json(db, SETTING_KEY, {}) or {}
    if isinstance(saved, dict):
        cfg.update({k: saved[k] for k in saved if k in DEFAULTS})
    cfg["enabled"] = bool(cfg["enabled"])
    for k, (lo, hi) in _RANGES.items():
        try:
            cfg[k] = max(lo, min(hi, int(cfg[k])))
        except (TypeError, ValueError):
            cfg[k] = DEFAULTS[k]
    return cfg


def set_settings(db: Session, patch: dict) -> dict:
    cfg = get_settings(db)
    for k, v in (patch or {}).items():
        if k == "enabled":
            if not isinstance(v, bool):
                raise ValueError("開關格式不對")
            cfg[k] = v
        elif k in _RANGES:
            lo, hi = _RANGES[k]
            if not isinstance(v, int) or isinstance(v, bool) or not lo <= v <= hi:
                raise ValueError("上限要填 %d～%d 的整數" % (lo, hi))
            cfg[k] = v
    appsettings.set_json(db, SETTING_KEY, cfg, commit=False)
    return cfg


# ── 共用 ──
def _text(v, name: str, maximum: int, required: bool = False) -> str:
    v = "" if v is None else v
    if not isinstance(v, str):
        raise ValueError(f"{name}格式不對")
    v = v.strip()
    if len(v) > maximum:
        raise ValueError(f"{name}最多 {maximum} 字")
    if required and not v:
        raise ValueError(f"請填{name}")
    if _CTRL.search(v):
        raise ValueError(f"{name}含有不允許的字元")
    return v


def _time(v) -> str:
    return v.strftime("%Y-%m-%d %H:%M:%S") if v else ""


def _event(db, item_id, actor, action, before=None, after=None, reason=None):
    db.add(FeedbackEvent(item_id=item_id, actor=actor, action=action, before_status=before,
                         after_status=after, reason=reason or None, at=dt.datetime.now()))


def _require_open(db) -> dict:
    cfg = get_settings(db)
    if not cfg["enabled"]:
        raise Forbidden("管理員目前關閉了新增回報")
    return cfg


def _check_daily(db: Session, user: str) -> None:
    """新增回報與留言共用一個「每人每日上限」。"""
    limit = get_settings(db)["daily_limit"]
    today = dt.datetime.combine(dt.date.today(), dt.time.min)
    n = sum(db.execute(select(func.count()).select_from(m).where(who == user, m.created_at >= today)).scalar()
            for m, who in ((FeedbackItem, FeedbackItem.reporter), (FeedbackComment, FeedbackComment.author)))
    if n >= limit:
        raise ValueError(f"今天的回報加留言已經 {n} 次，一人一天最多 {limit} 次")


def voters(db: Session, item_id: int, user: str, admin: bool) -> list[dict]:
    """目前 +1 的人（筆數＝清單上的數字）。含機密畫面的不列名單，只留筆數。"""
    it = _get(db, item_id, user, admin)
    rows = db.execute(select(FeedbackVote.username, User.display_name)
                      .outerjoin(User, User.username == FeedbackVote.username)
                      .where(FeedbackVote.item_id == it.id)
                      .order_by(FeedbackVote.created_at, FeedbackVote.username)).all()
    who = actors.namer(db, admin)
    return [{"no": f"V{n}", "name": "（機密：不列名單）" if it.confidential else who.stored(uname, name)}
            for n, (uname, name) in enumerate(rows, 1)]


def _get(db: Session, item_id: int, user: str, admin: bool) -> FeedbackItem:
    it = db.get(FeedbackItem, int(item_id))
    if it is None or (it.confidential and not admin and it.reporter != user):
        raise LookupError("查不到這筆回報，或你沒有權限看")   # 兩種情況同一句，不透露有沒有
    return it


def _counts(db, model, ids) -> dict:
    return dict(db.execute(select(model.item_id, func.count()).where(model.item_id.in_(ids))
                           .group_by(model.item_id)).all())


def _rows(db: Session, items: list, user: str, admin: bool) -> list[dict]:
    who = actors.namer(db, admin)
    ids = [i.id for i in items]
    votes, images, comments = (_counts(db, m, ids) for m in (FeedbackVote, FeedbackImage, FeedbackComment))
    mine = set(db.execute(select(FeedbackVote.item_id).where(FeedbackVote.username == user,
                                                             FeedbackVote.item_id.in_(ids))).scalars())
    return [{"id": i.id, "code": f"F{i.id}", "kind": i.kind, "kind_text": KINDS.get(i.kind, i.kind),
             "title": i.title, "page": i.page, "reporter": who.name(i.reporter),
             "reporter_name": who.stored(i.reporter, i.reporter_name), "mine": i.reporter == user,
             "status": i.status, "status_text": STATUS_TEXT.get(i.status, i.status), "resolution": i.resolution or "",
             "confidential": bool(i.confidential), "votes": votes.get(i.id, 0), "voted": i.id in mine,
             "images": images.get(i.id, 0), "comments": comments.get(i.id, 0),
             "created_at": _time(i.created_at), "updated_at": _time(i.updated_at)} for i in items]


def listing(db: Session, user: str, admin: bool) -> list[dict]:
    q = select(FeedbackItem).order_by(FeedbackItem.id.desc())
    if not admin:
        q = q.where((FeedbackItem.confidential.is_(False)) | (FeedbackItem.reporter == user))
    return _rows(db, list(db.execute(q).scalars()), user, admin)


def detail(db: Session, item_id: int, user: str, admin: bool) -> dict:
    it = _get(db, item_id, user, admin)
    r = _rows(db, [it], user, admin)[0]
    who = actors.namer(db, admin)
    imgs = db.execute(select(FeedbackImage).where(FeedbackImage.item_id == it.id)
                      .order_by(FeedbackImage.position)).scalars()
    cmts = db.execute(select(FeedbackComment).where(FeedbackComment.item_id == it.id)
                      .order_by(FeedbackComment.id)).scalars()
    evs = db.execute(select(FeedbackEvent).where(FeedbackEvent.item_id == it.id).order_by(FeedbackEvent.id)).scalars()
    history = []
    for n, e in enumerate(evs, 1):
        what = ACTION_TEXT.get(e.action, e.action)
        if e.action == "status":
            what = f"{STATUS_TEXT.get(e.before_status, e.before_status)} → {STATUS_TEXT.get(e.after_status, e.after_status)}"
        history.append({"no": f"H{n}", "at": _time(e.at), "actor": who.name(e.actor), "action": what, "reason": e.reason or ""})
    return {**r, "body": it.body, "app_version": it.app_version, "browser": it.browser,
            "image_list": [{"position": i.position, "filename": i.orig_name, "size": i.size} for i in imgs],
            "comment_list": [{"no": f"C{n}", "author": who.stored(c.author, c.author_name), "body": c.body,
                              "at": _time(c.created_at)} for n, c in enumerate(cmts, 1)],
            "history": history,
            "next": [{"status": s, "text": STATUS_TEXT[s], "needs_reason": s in NEEDS_REASON}
                     for s in TRANSITIONS.get(it.status, ())] if admin else [],
            "can_attach": admin or it.reporter == user,
            "can_mark_confidential": (admin or it.reporter == user) and not it.confidential}


# ── 寫入（不 commit）──
def create(db: Session, user: str, name: str, data: dict) -> FeedbackItem:
    _require_open(db)
    kind = data.get("kind")
    if kind not in KINDS:
        raise ValueError("請選類型（Bug 回報／許願）")
    title = _text(data.get("title"), "標題", 200, True)
    body = _text(data.get("body"), "說明", 5000)
    _check_daily(db, user)
    now = dt.datetime.now()
    it = FeedbackItem(kind=kind, title=title, body=body, page=_text(data.get("page"), "畫面", 100),
                      app_version=_text(data.get("app_version"), "版本", 40),
                      browser=_text(data.get("browser"), "瀏覽器", 300), reporter=user, reporter_name=name,
                      status="new", confidential=bool(data.get("confidential")), created_at=now, updated_at=now)
    db.add(it)
    db.flush()
    db.add(FeedbackVote(item_id=it.id, username=user, created_at=now))   # 提出人自己算 1 票
    _event(db, it.id, user, "created", after="new")
    db.flush()
    return it


def _dims(data: bytes, mime: str) -> tuple[int, int]:
    """不靠影像函式庫讀寬高：PNG 看 IHDR；JPEG 找 SOF 標記。讀不到回 (0, 0)。"""
    if mime == "image/png":
        if len(data) >= 24 and data[12:16] == b"IHDR":
            return int.from_bytes(data[16:20], "big"), int.from_bytes(data[20:24], "big")
        return 0, 0
    i = 2
    while i + 9 < len(data):
        if data[i] != 0xFF:
            return 0, 0
        m = data[i + 1]
        if m in (0xD8, 0x01) or 0xD0 <= m <= 0xD7:
            i += 2
            continue
        seg = int.from_bytes(data[i + 2:i + 4], "big")
        if m in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
            return int.from_bytes(data[i + 7:i + 9], "big"), int.from_bytes(data[i + 5:i + 7], "big")
        if seg < 2:
            return 0, 0
        i += 2 + seg
    return 0, 0


def _image_type(data: bytes, max_pixels: int) -> tuple[str, str]:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        mime, ext = "image/png", ".png"
    elif data.startswith(b"\xff\xd8\xff"):
        mime, ext = "image/jpeg", ".jpg"
    else:
        raise ValueError("截圖只收 PNG、JPG")
    w, h = _dims(data, mime)
    if not w or not h:
        raise ValueError("截圖檔案不完整，讀不到寬高")
    if w > max_pixels or h > max_pixels:
        raise ValueError(f"截圖太大（{w}×{h}），寬高最多 {max_pixels}")
    return mime, ext


def add_image(db: Session, item_id: int, user: str, admin: bool, data: bytes, orig_name: str,
              written: list) -> FeedbackImage:
    """written：新寫出的實體檔路徑放進去，呼叫端交易失敗時刪掉。"""
    cfg = _require_open(db)
    it = _get(db, item_id, user, admin)
    if not admin and it.reporter != user:
        raise Forbidden("只有提出人或管理員可以附截圖")
    if not data:
        raise ValueError("空檔案")
    if len(data) > cfg["max_image_mb"] * 1024 * 1024:
        raise ValueError("每張截圖最大 %d MB" % cfg["max_image_mb"])
    mime, ext = _image_type(data, cfg["max_pixels"])
    count, last = db.execute(select(func.count(), func.max(FeedbackImage.position))
                             .where(FeedbackImage.item_id == it.id)).one()
    if count >= cfg["max_images"]:
        raise ValueError("每筆截圖最多 %d 張" % cfg["max_images"])
    used = db.execute(select(func.coalesce(func.sum(FeedbackImage.size), 0))).scalar()
    if used + len(data) > cfg["total_mb"] * 1024 * 1024:
        raise ValueError("截圖總容量已滿，請用文字描述，並通知管理員調整上限")
    name = _text(orig_name or "截圖" + ext, "檔名", 300)
    stored = "fb_" + uuid.uuid4().hex + ext
    config.UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    path = config.UPLOAD_DIR / stored
    written.append(path)
    path.write_bytes(data)
    img = FeedbackImage(item_id=it.id, position=(last or 0) + 1, orig_name=name, stored_name=stored,
                        content_type=mime, size=len(data), uploaded_by=user, uploaded_at=dt.datetime.now())
    db.add(img)
    it.updated_at = dt.datetime.now()
    _event(db, it.id, user, "image", reason=name[:200])
    db.flush()
    return img


def image_path(db: Session, item_id: int, position: int, user: str, admin: bool):
    it = _get(db, item_id, user, admin)            # 看不到那一筆，就看不到它的截圖
    img = db.get(FeedbackImage, (it.id, int(position)))
    if img is not None:
        base = config.UPLOAD_DIR.resolve()
        p = (base / img.stored_name).resolve()
        if base in p.parents and p.exists():
            return p, img.content_type
    raise LookupError("查不到這張截圖")


def comment(db: Session, item_id: int, user: str, name: str, admin: bool, text) -> None:
    it = _get(db, item_id, user, admin)
    body = _text(text, "留言", 2000, True)
    _check_daily(db, user)
    db.add(FeedbackComment(item_id=it.id, author=user, author_name=name, body=body, created_at=dt.datetime.now()))
    it.updated_at = dt.datetime.now()
    _event(db, it.id, user, "comment", reason=body[:200])
    db.flush()


def vote(db: Session, item_id: int, user: str, admin: bool, want: bool) -> None:
    """重複 +1 不會多算（主鍵一人一票，先查再加）。提出人自己的票不能收回。"""
    it = _get(db, item_id, user, admin)
    have = db.get(FeedbackVote, (it.id, user))
    if want and have is None:
        db.add(FeedbackVote(item_id=it.id, username=user, created_at=dt.datetime.now()))
    elif not want and have is not None:
        if it.reporter == user:
            raise Conflict("提出人自己的那一票不能收回")
        db.delete(have)
    db.flush()


def mark_confidential(db: Session, item_id: int, user: str, admin: bool) -> None:
    it = _get(db, item_id, user, admin)
    if it.reporter != user and not admin:
        raise Forbidden("只有提出人或管理員可以設為含機密畫面")
    if not it.confidential:
        it.confidential = True
        it.updated_at = dt.datetime.now()
        _event(db, it.id, user, "confidential")
    db.flush()


def handle(db: Session, item_id: int, user: str, admin: bool, status, reply, expected) -> str:
    """管理員改狀態／回覆。expected＝畫面上看到的狀態，別人先改過就擋下，不覆蓋。回稽核用摘要。"""
    if not admin:
        raise Forbidden("只有管理員可以改狀態與回覆")
    it = _get(db, item_id, user, admin)
    reply = _text(reply, "回覆", 2000)
    if expected and expected != it.status:
        raise Conflict("這一筆剛被別人改過狀態，重新打開看最新狀態再處理")
    if not status:
        if not reply:
            raise ValueError("請選要改成的狀態，或填回覆")
        it.resolution = reply
        _event(db, it.id, user, "reply", reason=reply)
        what = "回覆"
    else:
        if status not in STATUS_TEXT:
            raise ValueError("狀態不對")
        if status not in TRANSITIONS.get(it.status, ()):
            raise Conflict(f"不能從「{STATUS_TEXT[it.status]}」直接改成「{STATUS_TEXT[status]}」")
        if status in NEEDS_REASON and not reply:
            raise ValueError(f"改成「{STATUS_TEXT[status]}」要寫理由（提出人看得到）")
        _event(db, it.id, user, "status", before=it.status, after=status, reason=reply)
        what = f"{STATUS_TEXT[it.status]}→{STATUS_TEXT[status]}"
        it.status = status
        if reply:                       # 沒填回覆：保留原本的回覆，不清掉
            it.resolution = reply
    it.updated_at = dt.datetime.now()
    db.flush()
    return what
