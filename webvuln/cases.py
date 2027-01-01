"""承辦疊加層服務：reconcile(隨匯入)、查詢、狀態轉移、可疑聲稱偵測。

穩定鍵沿用 query.vuln_key(finding) 的正規化，串成字串當 Case.vuln_key，確保 finding↔case 對得上。
寫入(狀態轉移)之權限控管屬 W4(登入+audit)；此層只保證規則正確與可測，端點串接見 main。
"""
from __future__ import annotations

import datetime as dt
import re
import unicodedata
from collections import Counter
from typing import Optional

from sqlalchemy import and_, func, or_, select
from sqlalchemy.orm import Session

from . import applyevents, identity, logic, names, query, rowkey  # noqa: F401  applyevents：掛上操作紀錄→事件
from .models import Case, Finding, ImportBatch


def key_str(f: Finding) -> str:
    return "|".join(query.vuln_key(f))


_PERSON_FIELDS = ("owner", "department")


def src_of(session: Session, f: Finding) -> dict:
    """這一列當批 Excel 寫的負責人／部門。匯入時就存在 f.excel_src；升版前的舊列從整列原始資料推，
    查不到的欄位：這一列現值就是現行指定值（被指定值改寫過）才用系統記下的原值，否則目前的值就是原值
    （指定值是後來的批次才設的，舊批沒被改過，不能拿別批的原值蓋它）。只讀不寫。"""
    if f.excel_src is not None:
        return f.excel_src
    from . import batchedit, names
    got = batchedit.excel_person(session, f) or {}
    c, looked, out = None, False, {}
    for field in _PERSON_FIELDS:
        cur = getattr(f, field)
        if field in got:
            out[field] = cur if names.collapse(got[field]) == names.collapse(cur) else got[field]
            continue
        if not looked:
            c, looked = session.execute(select(Case).where(Case.vuln_key == key_str(f))).scalars().first(), True
        ov = getattr(c, field + "_override") if c is not None else None
        overwritten = bool(ov) and names.collapse(cur) == names.collapse(ov)
        out[field] = getattr(c, field + "_excel") if overwritten else cur
    return out


def keep_src(session: Session, f: Finding) -> dict:
    """要改寫 finding 的負責人／部門之前一定先呼叫：把當批原值固定下來。"""
    if f.excel_src is None:
        f.excel_src = src_of(session, f)
    return f.excel_src


def reconcile(session: Session, batch: ImportBatch, commit: bool = True) -> dict:
    """把最新快照對到 case：見到的 upsert 並更新去正規化欄／source_closed；沒見到的標 orphan。

    回傳 {created, updated, orphaned} 計數。冪等：同一批重跑結果一致。
    """
    findings = session.execute(
        select(Finding).where(Finding.batch_id == batch.id)
    ).scalars().all()

    existing = {c.vuln_key: c for c in session.execute(select(Case)).scalars().all()}
    created = updated = 0
    seen: set[str] = set()

    for f in findings:
        k = key_str(f)
        if k in seen:
            continue  # 同一弱點在單批可能多列；一鍵一案
        seen.add(k)
        closed = (f.close_status == logic.CLOSE_DONE)
        c = existing.get(k)
        if c is None:
            session.add(Case(
                vuln_key=k, sheet_key=f.sheet_key, plugin_id=f.plugin_id, host=f.host,
                department=f.department, owner=f.owner, status=logic.PROGRESS_NONE,
                last_seen_batch_id=batch.id, is_orphan=False, source_closed=closed,
            ))
            created += 1
        else:
            c.department = f.department
            c.owner = f.owner
            c.host = f.host
            c.last_seen_batch_id = batch.id
            c.is_orphan = False
            c.source_closed = closed
            updated += 1

    orphaned = 0
    for k, c in existing.items():
        if k not in seen and not c.is_orphan:
            c.is_orphan = True
            orphaned += 1

    if commit:
        session.commit()
    else:
        session.flush()
    return {"created": created, "updated": updated, "orphaned": orphaned}


def apply_owner_overrides(session: Session, batch: ImportBatch, fresh: bool = False, commit: bool = True) -> int:
    """讓本批 finding 的負責人/部門＝當批 Excel 原值＋系統指定值(Case.owner_override/department_override)。
    重匯後指定值不被 Excel 洗掉；指定值收回／清掉後，回到舊批（刪批）也不會殘留。回傳改到的筆數(欄位計)。
    fresh＝剛匯入：轉過單的弱點先跟 Excel 比對（W26，見 transfers.judge_excel），
    再依記憶決定改過負責人的弱點現在是誰（W32-E，見 follow_source）。"""
    if fresh:
        from . import transfers
        transfers.judge_excel(session, batch)
        session.flush()
        follow_source(session, batch)   # 一定要在下面覆寫 finding 之前
    cs = session.execute(select(Case).where(
        (Case.owner_override.isnot(None)) | (Case.department_override.isnot(None)))).scalars().all()
    by_key = {c.vuln_key: c for c in cs}
    n = 0
    for f in session.execute(select(Finding).where(Finding.batch_id == batch.id)).scalars().all():
        c = by_key.get(key_str(f))
        for field in _PERSON_FIELDS:
            ov = getattr(c, field + "_override") if c is not None else None
            if ov:
                original = keep_src(session, f).get(field)
                setattr(c, field + "_excel", original)   # 清除覆蓋時還原用
                want = ov
            elif f.excel_src is not None:
                want = f.excel_src.get(field)
            else:
                continue
            if getattr(f, field) != want:
                setattr(f, field, want)
                n += 1
    if commit:
        session.commit()
    else:
        session.flush()
    return n


# ── 記住「來源是誰時，管理員改成誰」（W32-E）──
# 來源名字記得 → 用記得的那位；沒記過的新名字 → 用來源；來源空白 → 維持目前指定。記憶不會因為換人而清掉。
FOLLOW_SOURCE_ACTION = "owner_follow_source"    # 來源換人，負責人跟著換
FOLLOW_UNDO_ACTION = "owner_follow_restored"    # 來源回到記得的名字，恢復指定的人


def source_key(name) -> str:
    """比「是不是同一個來源」用：空白、全半形、大小寫寫法不同都算同一個。"""
    return names.owner_key(unicodedata.normalize("NFKC", str(name or ""))).casefold()


def group_of(vuln_key: str) -> str:
    """同鍵多列（…#2、#3）的共同鍵。"""
    return re.sub(r"#\d+$", "", vuln_key or "")


def pin_of(c: Case) -> dict:
    return {"owner": c.owner_override, "emp": c.owner_emp, "emp_for": c.owner_emp_for,
            "department": c.department_override}


def _first_by_key(session: Session, batch_id: int, keys=None) -> dict:
    out: dict = {}
    for f in session.execute(select(Finding).where(Finding.batch_id == batch_id).order_by(Finding.id)).scalars():
        k = key_str(f)
        if keys is None or k in keys:
            out.setdefault(k, f)
    return out


def _in_group(column, base: str):
    """資料庫端先篩出 base 與 base#…（"$" 是 "#" 的下一個字元，範圍查詢吃得到索引；LIKE 吃不到）。
    只是初篩，呼叫端仍要用 group_of 比對。"""
    return or_(column == base, and_(column >= base + "#", column < base + "$"))


def _group_by_key(session: Session, f0: Finding, base: str) -> dict:
    """同 _first_by_key(f0 那一批) 裡屬於 base 這組的部分，但只讀那幾列。
    逐筆批次改負責人會每筆呼叫一次，整批重讀會慢到十倍以上。"""
    q = select(Finding).where(Finding.batch_id == f0.batch_id)
    if base.startswith(rowkey.PREFIX):
        q = q.where(_in_group(Finding.row_key, base))
    else:   # 舊制鍵（沒有 row_key）：鍵是 Python 端組的，用工作表＋Plugin 初篩
        q = q.where(func.coalesce(Finding.sheet_key, "") == (f0.sheet_key or ""),
                    func.coalesce(Finding.plugin_id, "") == (f0.plugin_id or ""))
    out: dict = {}
    for f in session.execute(q.order_by(Finding.id)).scalars():
        k = key_str(f)
        if group_of(k) == base:
            out.setdefault(k, f)
    return out


def _other_batches(session: Session, batch_id: int) -> list:
    return session.execute(select(ImportBatch.id).where(ImportBatch.id != batch_id)
                           .order_by(ImportBatch.imported_at.desc(), ImportBatch.id.desc())).scalars().all()


def _last_source_owner(session: Session, batch_id: int, keys: set) -> dict:
    """{vuln_key: 之前各批最後一次非空白的來源負責人}；出現過但一直空白＝""；沒出現過＝不在結果裡。"""
    out: dict = {}
    pending = set(keys)
    for bid in _other_batches(session, batch_id):
        if not pending:
            break
        for k, f in _first_by_key(session, bid, pending).items():
            name = src_of(session, f).get("owner")
            out[k] = name if source_key(name) else ""
            if out[k]:
                pending.discard(k)
    return out


def _backfill_pins(session: Session, batch_id: int, cs: dict, now: dict) -> None:
    """升版前就有的指定值沒有記憶：用之前最新一批的來源原值建立；沒有舊批就用記下的 Excel 原值，
    再沒有就當作這批的來源就是當初那一個。"""
    todo = {k for k, c in cs.items() if c.owner_override and c.owner_pins is None}
    if not todo:
        return
    last = _last_source_owner(session, batch_id, todo)
    for k in todo:
        c = cs[k]
        if k in last:
            name = last[k]
        elif source_key(c.owner_excel):
            name = c.owner_excel
        elif k in now:
            name = now[k]
        else:
            continue
        c.owner_pins = {source_key(name): pin_of(c)}


def follow_source(session: Session, batch: ImportBatch) -> int:
    """最新一批換了（匯入、刪批）之後，依記憶決定有指定過負責人的弱點現在是誰。回傳改變的弱點數。
    轉單中的不動（transfers 自己的規則）；只指定過部門的不動。不 commit。"""
    from . import transfers
    from .models import AuditLog
    moved = {k for k, it in transfers._latest_active(session).items() if it.status == "applied"}
    cs = {c.vuln_key: c for c in session.execute(select(Case).where(
        (Case.owner_override.isnot(None)) | (Case.owner_pins.isnot(None)))).scalars() if c.vuln_key not in moved}
    if not cs:
        return 0
    groups = {group_of(k) for k in cs}
    rows = {k: f for k, f in _first_by_key(session, batch.id).items() if group_of(k) in groups and k not in moved}
    now = {k: src_of(session, f).get("owner") for k, f in rows.items()}
    _backfill_pins(session, batch.id, cs, now)
    before = {k: dict(c.owner_pins or {}) for k, c in cs.items()}

    # 同鍵多列列序對調：自己沒記過這個來源、而同組在這批只有這一列是它 → 把別列的記憶搬過來
    same = Counter((group_of(k), source_key(v)) for k, v in now.items())
    for k, name in now.items():
        s = source_key(name)
        if not s or s in before.get(k, {}) or same[(group_of(k), s)] != 1:
            continue
        donor = next((j for j in sorted(before) if j != k and group_of(j) == group_of(k) and s in before[j]), None)
        if donor is None:
            continue
        c = cs.get(k) or _get_or_create_case(session, rows[k])
        cs[k] = c
        c.owner_pins = dict(c.owner_pins or {}, **{s: before[donor][s]})
        cs[donor].owner_pins = {x: v for x, v in (cs[donor].owner_pins or {}).items() if x != s}

    changes = []   # (key, case, 原指定, 原部門指定, 來源名字, 有沒有記憶)
    for k, name in now.items():
        c, s = cs.get(k), source_key(name)
        if c is None or not s or c.owner_pins is None:
            continue   # 來源空白＝維持目前指定
        pin = c.owner_pins.get(s)
        was, was_dept = c.owner_override, c.department_override
        if pin is None and was and source_key(was) == s:
            continue   # 來源改成的正是系統上指定的那位：畫面沒有換人，指定值與員編留著
        tied = bool(was_dept) and any(p.get("department") == was_dept for p in before.get(k, {}).values())
        if pin is None:
            identity.write_owner(c, None)
            if tied:
                c.department_override = None
        else:
            identity.write_owner(c, pin["owner"], pin.get("emp"), pin.get("emp_for"))
            if pin.get("department"):
                c.department_override = pin["department"]
            elif tied:
                c.department_override = None
        src = src_of(session, rows[k])
        c.owner = c.owner_override or name
        c.department = c.department_override or src.get("department")
        if c.owner_override is None:
            c.owner_excel = name
        if c.department_override is None:
            c.department_excel = None
        if (was, was_dept) != (c.owner_override, c.department_override):
            changes.append((k, c, was, was_dept, name, pin is not None))

    if changes:
        prev = next(iter(_other_batches(session, batch.id)), None)
        shown = _first_by_key(session, prev, {x[0] for x in changes}) if prev is not None else {}
        for k, c, was, was_dept, name, remembered in changes:
            old = was or (shown[k].owner if k in shown else None) or "空白"
            text = ("來源是 %s（系統記得改過），負責人從 %s 改回 %s" % (name, old, c.owner) if remembered
                    else "來源換成 %s，負責人從 %s 改成 %s" % (name, old, c.owner))
            if was_dept != c.department_override:
                text += "，部門改成 %s" % (c.department or "空白")
            session.add(AuditLog(username="系統", action=FOLLOW_UNDO_ACTION if remembered else FOLLOW_SOURCE_ACTION,
                                 target="vuln:%s" % k, detail=text + "（匯入批次 %d）" % batch.id))
    session.flush()
    return len(changes)


def remember(session: Session, c: Case, f0: Finding) -> None:
    """人工改了負責人（或部門）之後呼叫：記下「這批的來源名字 → 現在指定的人」；清空指定就忘掉這個來源。
    同鍵多列裡只有這一列是這個來源時，別列留著的同一筆記憶一起拿掉（清掉之後不會又從別列冒回來）。"""
    s = source_key(src_of(session, f0).get("owner"))
    pins = dict(c.owner_pins or {})
    if c.owner_override:
        pins[s] = pin_of(c)
    else:
        pins.pop(s, None)
    c.owner_pins = pins
    base = group_of(c.vuln_key)
    others = [o for o in session.execute(select(Case).where(_in_group(Case.vuln_key, base))).scalars()
              if o is not c and o.vuln_key != c.vuln_key and group_of(o.vuln_key) == base and s in (o.owner_pins or {})]
    if not others:
        return
    first = _group_by_key(session, f0, base)
    if sum(1 for f in first.values() if source_key(src_of(session, f).get("owner")) == s) == 1:
        for o in others:
            o.owner_pins = {x: v for x, v in o.owner_pins.items() if x != s}


AUTO_RESOLVE_ACTION = "auto_resolve_submit"


def auto_resolve_submitted(session: Session, batch: ImportBatch, commit: bool = True) -> int:
    """匯入新批後，自動解除已有結論的「送審中」（2026-10-19）。冪等：解除過的就不是送審中，不會再處理。
      - 展延送審中：Excel 處置階段變成 首次展延中／例外管理中 → 資安已核准，清掉標記
      - 例外送審中：Excel 處置階段變成 例外管理中 → 資安已核准，清掉標記
      - 已結案：結案就不需要等核准，清掉標記
    到期日／階段一律照 Excel（匯入時已算好），所以清掉後這筆自然落到「已核准」並用資安的日期。
    每筆解除都寫一筆操作紀錄（username＝系統），這一筆的歷程看得到。回傳解除筆數。"""
    from .models import AuditLog
    cs = session.execute(select(Case).where(Case.status.in_(logic.PROGRESS_SUBMITTED))).scalars().all()
    if not cs:
        return 0
    first: dict = {}
    for f in session.execute(select(Finding).where(Finding.batch_id == batch.id)
                             .order_by(Finding.id)).scalars().all():
        first.setdefault(key_str(f), f)   # 同鍵多列取第一列（同 reconcile：一鍵一案）
    now = dt.datetime.now()
    # 上一批（續申請判斷用，V2.116）：標送審中時已在有效核准期內（送的是續申請），
    # 這批的處置階段與到期日跟上一批一模一樣＝資安還沒動，不能當成核准（Antigravity 檢核 #4）
    prev_b = session.execute(select(ImportBatch).where(ImportBatch.id != batch.id)
                             .order_by(ImportBatch.imported_at.desc(), ImportBatch.id.desc()).limit(1)).scalars().first()
    prev: dict = {}
    if prev_b is not None:
        for pf in session.execute(select(Finding).where(Finding.batch_id == prev_b.id)
                                  .order_by(Finding.id)).scalars().all():
            prev.setdefault(key_str(pf), pf)
    n = 0
    for c in cs:
        f = first.get(c.vuln_key)
        if f is None:
            continue   # 這批沒有這筆（來源消失）→ 標記留著，不猜
        closed = f.close_status == logic.CLOSE_DONE
        # 核准要「還有效」才算（2026-10-19）：例外／展延今天已過期＝核准已失效，承辦送的是續申請，標記留著
        valid = f.effective_due is None or f.effective_due >= now.date()
        if not closed and not (logic.submit_reflected(c.status, f.stage) and valid):
            continue
        pf = prev.get(c.vuln_key)
        if (not closed and pf is not None and prev_b is not None and c.status_changed_at is not None
                and prev_b.imported_at is not None and c.status_changed_at >= prev_b.imported_at
                and pf.stage == f.stage and pf.effective_due == f.effective_due):
            continue   # 續申請：Excel 沒變，資安還沒核准，標記留著
        old = c.status
        if closed:
            detail = {"progress": f"{old}→（已結案，自動解除）", "close_status": f.close_status}
        else:
            detail = {"progress": f"{old}→（資安已核准，自動解除）", "stage": f.stage,
                      "due": f.effective_due.isoformat() if f.effective_due else ""}
        c.status = logic.PROGRESS_NONE
        c.status_changed_at = now
        session.add(AuditLog(username="系統", action=AUTO_RESOLVE_ACTION, target=f"vuln:{c.vuln_key}",
                             detail=str(detail), at=now))
        n += 1
    if n:
        if commit:
            session.commit()
        else:
            session.flush()
    return n


AUTO_RESOLVE_CONFIRM_ACTION = "auto_resolve_confirm"


def _confirm_text(by, date, basis) -> str:
    return "%s／%s／%s" % (by or "", date.isoformat() if hasattr(date, "isoformat") else (date or ""), basis or "")


def auto_resolve_confirmed(session: Session, batch: ImportBatch, commit: bool = True) -> int:
    """匯入新批後，自動解除「資安已確認結案」（2026-10-28）：最新一批這筆已不是未結案（Excel 終於更新了）
    → 清掉狀態與證據，留操作紀錄（含原本的確認人／日期／依據）。這批沒有這筆（來源消失）→ 留著不動。冪等。"""
    from .models import AuditLog
    cs = session.execute(select(Case).where(Case.status == logic.PROGRESS_SEC_CONFIRMED)).scalars().all()
    if not cs:
        return 0
    first: dict = {}
    for f in session.execute(select(Finding).where(Finding.batch_id == batch.id)
                             .order_by(Finding.id)).scalars().all():
        first.setdefault(key_str(f), f)
    now = dt.datetime.now()
    n = 0
    for c in cs:
        f = first.get(c.vuln_key)
        if f is None or f.close_status == logic.CLOSE_OPEN:
            continue
        detail = {"progress": "%s→（資安 Excel 已結案，自動解除（原確認：%s））" % (
                      c.status, _confirm_text(c.confirm_by, c.confirm_date, c.confirm_basis)),
                  "close_status": f.close_status}
        c.status = logic.PROGRESS_NONE
        c.status_changed_at = now
        c.confirm_by = c.confirm_date = c.confirm_basis = None
        session.add(AuditLog(username="系統", action=AUTO_RESOLVE_CONFIRM_ACTION, target=f"vuln:{c.vuln_key}",
                             detail=str(detail), at=now))
        n += 1
    if n:
        if commit:
            session.commit()
        else:
            session.flush()
    return n


def _get_or_create_case(session: Session, f0: Finding) -> Case:
    c = session.execute(select(Case).where(Case.vuln_key == key_str(f0))).scalars().first()
    if c is None:
        c = Case(vuln_key=key_str(f0), sheet_key=f0.sheet_key, plugin_id=f0.plugin_id, host=f0.host,
                 department=f0.department, owner=f0.owner, status=logic.PROGRESS_NONE,
                 last_seen_batch_id=f0.batch_id, is_orphan=False)
        session.add(c)
    return c


def set_overlay(session: Session, finding_id: int, fields: dict, commit: bool = True,
                rows_by_key: Optional[dict] = None, person=None, reassigned: bool = False,
                memo: bool = True) -> dict:
    """管理員在系統內改一筆弱點的可寫欄位（存疊加層、重匯不洗掉、不動 Excel）。
    fields 只改有給的鍵：
      - 'owner' → Case.owner_override，並即時套到最新快照同鍵 finding 的 owner
      - 'note'  → Case.track_note（管理追蹤備註，純系統、不碰 Excel 原備註）
    空字串＝清除該覆蓋。
    person＝從名錄挑到的那一筆；reassigned＝轉單這種明講換人的（沒員編也要清掉舊的）。員編跟著負責人一起寫。
    memo＝False（轉單）不記進「來源→指定的人」。
    rows_by_key（批次用）：{vuln_key: 最新一批的各列}，呼叫端每個請求建一次，免得每筆都整批重讀。"""
    f0 = session.get(Finding, finding_id)
    if f0 is None:
        raise ValueError("弱點不存在")
    if fields.get("rescan_sent"):   # 已送複掃只能勾在結案申請中（W15）
        if "progress" in fields:
            after_prog = (fields["progress"] or "").strip()
        else:
            after_prog = session.execute(select(Case.status).where(Case.vuln_key == key_str(f0))).scalars().first()
        if after_prog != logic.PROGRESS_RESCAN:
            raise ValueError("處理進度是「結案申請中」才能勾「已送複掃」")
    # 先驗證、再動任何欄位（2026-10-19）：驗不過就整筆不改，批次迴圈接著 commit 也不會把別的欄位偷偷寫進去
    new_prog = None
    evidence = None   # 資安已確認結案的證據 (by, date, basis)；None＝不動
    if "progress" in fields:
        new_prog = (fields["progress"] or "").strip()
        if new_prog and new_prog not in logic.PROGRESS_VALUES:
            raise ValueError("處理進度不認得：%s" % new_prog)
        if new_prog == logic.PROGRESS_SEC_CONFIRMED:
            evidence = _check_evidence(session, f0, fields)
        else:
            evidence = (None, None, None)   # 清掉／改成別的狀態 → 證據一起清
    vk = key_str(f0)
    c = _get_or_create_case(session, f0)
    out = {"vuln_key": vk, "updated": 0}

    def latest_rows() -> list:
        if rows_by_key is not None:
            return rows_by_key.get(vk, [])
        latest = query.latest_batch(session)
        return [f for f in session.execute(select(Finding).where(Finding.batch_id == latest.id)).scalars().all()
                if key_str(f) == vk] if latest else []

    if "owner" in fields:
        ov = (fields["owner"] or "").strip() or None
        targets = latest_rows()
        before_name = targets[0].owner if targets else (c.owner_override or c.owner)
        if ov and not c.owner_override and targets:
            c.owner_excel = src_of(session, targets[0])["owner"]   # 第一次覆蓋：記下 Excel 原值
        for f in targets:
            if ov:
                keep_src(session, f)
                f.owner = ov
                out["updated"] += 1
            elif c.owner_override:   # 清除覆蓋 → 立刻還原 Excel 原值
                f.owner = keep_src(session, f)["owner"]
                out["updated"] += 1
        if identity.assign_owner(c, ov, before_name, person, reassigned):
            identity.reassign(session, targets)
        out["owner"] = ov
    if "department" in fields:
        dv = (fields["department"] or "").strip() or None
        targets = latest_rows()
        if dv and not c.department_override and targets:
            c.department_excel = src_of(session, targets[0])["department"]
        for f in targets:
            if dv:
                keep_src(session, f)
                f.department = dv
            elif c.department_override:
                f.department = keep_src(session, f)["department"]
        if not dv and c.department_override:
            c.department = src_of(session, targets[0])["department"] if targets else c.department_excel
        c.department_override = dv
        c.department = dv or c.department
        out["department"] = dv
    if memo and ("owner" in fields or "department" in fields):
        rows = latest_rows()
        if rows:
            s0 = source_key(src_of(session, rows[0]).get("owner"))
            pinned = (c.owner_pins or {}).get(s0)
            # 改負責人一定記；只改部門時，這個來源本來就記著同一位才一起更新
            if "owner" in fields or (pinned and pinned.get("owner") == c.owner_override):
                remember(session, c, rows[0])
    if "note" in fields:
        c.track_note = (fields["note"] or "").strip() or None
        out["note"] = c.track_note
    if "target_date" in fields:
        c.target_date = logic.parse_iso_date(fields["target_date"])
        out["target_date"] = c.target_date.isoformat() if c.target_date else None
    if "progress" in fields:
        # 管理人手動處理進度(處理中/等複掃/送審中/清空)；更新標記時間供複掃三態／送審逾時對帳
        new = new_prog   # 已在最前面驗證過
        # 進度沒變就不動標記時間（2026-10-19）：編輯視窗每次存檔都會帶進度，
        # 只改備註就重設時間，「送審逾時」永遠不會到。
        # 進度真的有變才記進操作紀錄（裁判判定：只改備註也帶同一個進度，不能讓申請統計多出一個假的送審日）
        out["progress_changed"] = new != (c.status or "")
        if new != (c.status or "") or c.status_changed_at is None:
            c.status_changed_at = dt.datetime.now()
        c.status = new
        out["progress"] = c.status
        if evidence is not None:
            c.confirm_by, c.confirm_date, c.confirm_basis = evidence
            if new == logic.PROGRESS_SEC_CONFIRMED:   # 操作紀錄／歷程要看得到證據
                out["confirm_by"] = c.confirm_by
                out["confirm_date"] = c.confirm_date.isoformat()
                out["confirm_basis"] = c.confirm_basis
    if "rescan_sent" in fields:   # 放在進度之後：勾的時間要不早於標記時間
        was = logic.rescan_sent(c.status, c.rescan_sent_at, c.status_changed_at)
        want = bool(fields["rescan_sent"])
        if want != was:
            c.rescan_sent_at = dt.datetime.now() if want else None
            out["rescan_sent"] = want   # 只有真的變了才回傳／記操作紀錄
    if commit:
        session.commit()
    else:
        session.flush()
    return out


def _check_evidence(session: Session, f0: Finding, fields: dict) -> tuple:
    """設「資安已確認結案」一定要有證據：確認人、確認日期(≤今天)、依據。沒帶就沿用原本的（只限原本就是這個狀態）。
    Excel 已不是未結案的列不能設（不需要）。不合格丟 ValueError（端點轉 400）。"""
    if f0.close_status != logic.CLOSE_OPEN:
        raise ValueError("這筆在 Excel 已不是未結案，不需要標「資安已確認結案」")
    cur = session.execute(select(Case).where(Case.vuln_key == key_str(f0))).scalars().first()
    keep = cur is not None and cur.status == logic.PROGRESS_SEC_CONFIRMED

    def pick(k, old):
        if k in fields and fields[k] is not None:
            return fields[k]
        return old if keep else None
    by = str(pick("confirm_by", cur.confirm_by if cur else None) or "").strip()
    basis = str(pick("confirm_basis", cur.confirm_basis if cur else None) or "").strip()
    raw_date = pick("confirm_date", cur.confirm_date if cur else None)
    d = logic.parse_iso_date(raw_date) if raw_date not in (None, "") else None
    missing = [n for n, v in (("確認人", by), ("確認日期", d), ("依據", basis)) if not v]
    if raw_date not in (None, "") and d is None:
        raise ValueError("確認日期格式不對（要 YYYY-MM-DD）：%s" % raw_date)
    if missing:
        raise ValueError("設「資安已確認結案」要附證據，缺：" + "、".join(missing))
    if d > dt.date.today():
        raise ValueError("確認日期不能晚於今天：%s" % d.isoformat())
    return by[:100], d, basis[:500]


def set_owner(session: Session, finding_id: int, owner: Optional[str]) -> dict:
    """相容舊呼叫：只改負責人。"""
    return set_overlay(session, finding_id, {"owner": owner})


def _is_suspect(c: Case, latest: Optional[ImportBatch]) -> bool:
    """標『等複掃』但來源仍未結，且已跨過一次新匯入仍未結 → 可疑(見 logic.classify_rescan)。"""
    return logic.classify_rescan(
        c.status, c.source_closed, c.status_changed_at,
        latest.imported_at if latest else None) == logic.RESCAN_SUSPECT


def _row(c: Case, latest: Optional[ImportBatch]) -> dict:
    return {
        "id": c.id, "vuln_key": c.vuln_key, "sheet_key": c.sheet_key,
        "plugin_id": c.plugin_id, "host": c.host, "department": c.department,
        "owner": c.owner, "status": c.status, "note": c.note,
        "is_orphan": c.is_orphan, "source_closed": c.source_closed,
        "suspect": _is_suspect(c, latest),
        "updated_at": c.updated_at.isoformat() if c.updated_at else None,
        "status_changed_at": c.status_changed_at.isoformat() if c.status_changed_at else None,
    }


def _visible(session: Session) -> list:
    """看得到範圍內的案件（用覆蓋後的負責人／部門判斷，W23）。"""
    cs = session.execute(select(Case)).scalars().all()
    sc = query.VIEW_SCOPE.get()
    if sc is None:
        return cs
    def emp(c):   # 只有挑的那個名字還是現任負責人才算數
        return c.owner_emp if c.owner_emp and c.owner_emp_for == names.owner_key(c.owner_override or c.owner) else None

    return [c for c in cs if sc.sees(c.owner_override or c.owner, c.department_override or c.department, emp(c))]


def list_cases(session: Session, status: Optional[str] = None, department: Optional[str] = None,
               orphan: Optional[bool] = None, suspect: Optional[bool] = None) -> list[dict]:
    latest = query.latest_batch(session)
    rows = [_row(c, latest) for c in _visible(session)]
    if status:
        rows = [r for r in rows if r["status"] == status]
    if department and department != "全部":
        rows = [r for r in rows if r["department"] == department]
    if orphan is not None:
        rows = [r for r in rows if r["is_orphan"] == orphan]
    if suspect is not None:
        rows = [r for r in rows if r["suspect"] == suspect]
    rows.sort(key=lambda r: (not r["suspect"], not r["is_orphan"], r["status"]))
    return rows


def purge_orphans(session: Session) -> int:
    """刪除所有『已消失』(is_orphan) 案件：來源快照已無此弱點的舊案件紀錄。
    回傳刪除筆數。不影響現有弱點(finding)與仍在來源的案件。申請事件保留，同一交易寫入歸屬（W16）。"""
    from . import batchedit
    session.rollback()   # 先結束讀取交易，拿到寫入鎖才讀
    batchedit.lock_for_write(session)
    orphans = session.execute(select(Case).where(Case.is_orphan.is_(True))).scalars().all()
    n = len(orphans)
    for c in orphans:
        applyevents.stamp(session, c)
        session.delete(c)
    session.commit()
    return n


def suspect_count(session: Session) -> int:
    latest = query.latest_batch(session)
    return sum(1 for c in _visible(session) if _is_suspect(c, latest))
