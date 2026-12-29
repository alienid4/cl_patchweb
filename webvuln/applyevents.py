"""申請事件表（W16）：處理進度每變一次記一列，跟著寫入它的那個交易一起 commit／rollback。

為什麼：申請累計原本只靠「操作紀錄＋現存案件」回推，清掉已消失案件、弱點鍵轉換、換機還原後就少算了。
寫入點：操作紀錄寫入時自動記（批次修改、整批復原、匯入自動解除都走操作紀錄）；
承辦狀態還原沒有逐筆操作紀錄，由 casebackup 呼叫 record()。事件只新增、不刪。
"""
from __future__ import annotations

import ast
import datetime as dt

from sqlalchemy import event, insert, select, update

from .models import ApplyEvent, AuditLog, Case, Finding

ACTIONS = ("set_overlay", "auto_resolve_submit")   # 後者＝cases.AUTO_RESOLVE_ACTION


def _from_audit(a) -> dict | None:
    """操作紀錄 → 事件欄位；跟進度無關或解析不了回 None。"""
    target = a.target or ""
    if a.action not in ACTIONS or not target.startswith("vuln:") or "progress" not in (a.detail or ""):
        return None
    try:
        d = ast.literal_eval(a.detail)
    except (ValueError, SyntaxError):
        return None
    if not isinstance(d, dict) or "progress" not in d:
        return None

    def num(v):
        return v if isinstance(v, int) else None
    return {"audit_id": a.id, "vuln_key": target[5:], "at": a.at or dt.datetime.now(), "action": a.action,
            "progress": str(d.get("progress") or ""), "batch_no": num(d.get("batch_no")),
            "undo_of": num(d.get("batch_undo")), "username": a.username}


def _snapshot(conn, key: str) -> dict:
    """事件當下這筆是誰的：案件疊加層（指定值優先），沒有就用最後一次出現的弱點列。"""
    c = Case.__table__.c
    r = conn.execute(select(c.sheet_key, c.plugin_id, c.host, c.department, c.owner,
                            c.department_override, c.owner_override).where(c.vuln_key == key)).first()
    if r is not None:
        return {"sheet_key": r.sheet_key, "plugin_id": r.plugin_id, "host": r.host,
                "department": r.department_override or r.department, "owner": r.owner_override or r.owner}
    f = Finding.__table__.c
    r = conn.execute(select(f.sheet_key, f.plugin_id, f.host, f.department, f.owner)
                     .where(f.row_key == key).order_by(f.id.desc()).limit(1)).first()
    return dict(r._mapping) if r is not None else {}


@event.listens_for(AuditLog, "after_insert")
def _on_audit(_mapper, connection, a) -> None:
    row = _from_audit(a)
    if row:
        connection.execute(insert(ApplyEvent.__table__).values(**row, **_snapshot(connection, row["vuln_key"])))


def record(session, key: str, progress: str, action: str, since=None, username=None) -> None:
    """不經操作紀錄的進度變更（承辦狀態還原）。不 commit。"""
    session.flush()   # 先寫出案件，快照才讀得到
    session.add(ApplyEvent(vuln_key=key, at=dt.datetime.now(), since=since, action=action,
                           progress=progress or "", username=username, **_snapshot(session.connection(), key)))


def stamp(session, c: Case) -> None:
    """案件要被清掉前，把它目前的歸屬寫進事件（之後靠這個判斷誰看得到）。不 commit。"""
    session.execute(update(ApplyEvent).where(ApplyEvent.vuln_key == c.vuln_key).values(
        sheet_key=c.sheet_key, plugin_id=c.plugin_id, host=c.host,
        department=c.department_override or c.department, owner=c.owner_override or c.owner))


def rename(session, mapping: dict) -> int:
    """弱點鍵轉換：事件改掛新鍵（一筆舊鍵對到多列只掛第一列，累計不虛增）。不 commit。"""
    n = 0
    for old, targets in mapping.items():
        if targets:
            n += session.execute(update(ApplyEvent).where(ApplyEvent.vuln_key == old)
                                 .values(vuln_key=targets[0])).rowcount
    return n


def backfill(session) -> int:
    """把還沒有事件的操作紀錄補成事件（升版、或退回舊版又升上來）。冪等。"""
    have = set(session.execute(select(ApplyEvent.audit_id).where(ApplyEvent.audit_id.isnot(None))).scalars())
    n = 0
    for a in session.execute(select(AuditLog).where(AuditLog.action.in_(ACTIONS)).order_by(AuditLog.id)).scalars():
        if a.id in have:
            continue
        row = _from_audit(a)
        if row:
            session.add(ApplyEvent(**row, **_snapshot(session.connection(), row["vuln_key"])))
            n += 1
    if n:
        session.commit()
    return n
