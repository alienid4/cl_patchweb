"""AI 表格匯入（W25）：把「申請書轉成的固定表格」解析、嚴格檢查、算出每一筆會改什麼。

本模組只讀不寫。實際寫入一律走批次修改（W24，main._run_bulk）與轉單（W26，transfers.apply）。
貼上的內容一律當資料；系統不串接任何 AI。
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import re
import unicodedata
from typing import Callable, Optional

from sqlalchemy import select
from sqlalchemy.orm import Session

from . import batchedit, cases, directory, logic, names, query, transfers
from .models import AuditLog, Case

AUDIT_ACTION = "table_import"
UNCHECKED_OWNER = "名錄未匯入，姓名未檢查"
COLUMNS = ("組別", "IP", "弱點編號", "申請書台數", "處理進度", "預計完成日", "負責人", "部門", "原因")

# 白話寫法：看不出是展延、例外還是結案 → 要人選，不可猜
_AMBIGUOUS = {"已送資安", "等資安改excel", "已送完、等資安改excel", "已送完,等資安改excel", "已送完等資安改excel"}
PROGRESS_CHOICES = (logic.PROGRESS_SUBMIT_EXT, logic.PROGRESS_SUBMIT_EXC, logic.PROGRESS_RESCAN)
_ALLOWED_PROGRESS = (logic.PROGRESS_WIP, logic.PROGRESS_APPLY_EXT, logic.PROGRESS_APPLY_EXC,
                     logic.PROGRESS_SUBMIT_EXT, logic.PROGRESS_SUBMIT_EXC, logic.PROGRESS_RESCAN)

_IP = r"\d{1,3}(?:\.\d{1,3}){3}"
_IP_ONLY = re.compile(r"^%s$" % _IP)
_RANGE = re.compile(r"^(%s)-(%s|\d{1,3})$" % (_IP, _IP))
_JOIN = re.compile(r"(%s)[ \t]*[-~～〜－–—−﹣‐‑][ \t]*(?=\d)" % _IP)
_SPLIT = re.compile(r"[\s,;，、；]+")
_SEPARATOR = re.compile(r"^[\s|:\-]+$")
_TODO = re.compile(r"^[\s#>*]*要你確認[\s*]*[:：]?[\s*]*(.*)$")
_DATE = re.compile(r"^(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})$")
_OWNER_EMP = re.compile(r"^(.*?)\s*[(（]\s*([A-Za-z0-9]{1,50})\s*[)）]$")
_BLANK = {"-", "－", "—"}


def _err(row, column, message) -> dict:
    return {"row": row, "column": column, "message": message}


def _half(s: str) -> str:
    return unicodedata.normalize("NFKC", s)


def _head(cell: str) -> str:
    t = _half(cell).replace("*", "").replace("`", "")
    t = re.sub(r"\s+", "", t)
    return "IP" if t.upper() == "IP" else t


def _split_md(line: str) -> list[str]:
    s = line.strip()
    if s.startswith("|"):
        s = s[1:]
    if s.endswith("|") and not s.endswith("\\|"):
        s = s[:-1]
    return [c.replace("\\|", "|").strip() for c in re.split(r"(?<!\\)\|", s)]


def _split_tab(line: str) -> list[str]:
    out = []
    for c in line.split("\t"):
        c = c.strip()
        if len(c) >= 2 and c[0] == '"' and c[-1] == '"':
            c = c[1:-1].replace('""', '"').strip()
        out.append(c)
    return out


def split_table(text: str) -> dict:
    """回 {columns, rows:[{欄名:值}], unknown_columns, todo, errors}。表格以外的文字略過。"""
    out = {"columns": [], "rows": [], "unknown_columns": [], "todo": [], "errors": []}
    lines = (text or "").replace("\ufeff", "").replace("\r\n", "\n").replace("\r", "\n").split("\n")

    # 「要你確認」清單：抽出來，表格在它前面為止
    body, todo, in_todo = [], [], False
    for line in lines:
        m = _TODO.match(line)
        if m and not in_todo:
            in_todo = True
            if m.group(1).strip():
                todo.append(m.group(1).strip())
            continue
        if in_todo:
            t = line.strip().strip("`").strip()
            if t:
                todo.append(t)
        else:
            body.append(line)
    out["todo"] = [t for t in todo if t.strip(" -*。.0123456789、") not in ("", "無")]

    head_at, split = None, None
    for i, line in enumerate(body):
        for fn in ((_split_md,) if "|" in line else (_split_tab,)):
            if "IP" in [_head(c) for c in fn(line)]:
                head_at, split = i, fn
        if head_at is not None:
            break
    if head_at is None:
        out["errors"].append(_err(None, "IP", "找不到表格：第一列要是欄名，而且一定要有「IP」欄（用 Tab 或 | 分隔）"))
        return out

    heads = [_head(c) for c in split(body[head_at])]
    out["columns"] = heads
    for h in heads:
        if h and h not in COLUMNS:
            out["unknown_columns"].append(h)
        if h and heads.count(h) > 1:
            out["errors"].append(_err(None, h, "欄名「%s」出現兩次" % h))
    if out["errors"]:
        out["errors"] = out["errors"][:1]
        return out

    markdown = split is _split_md
    single = len(heads) == 1
    ended = False
    for line in body[head_at + 1:]:
        stripped = line.strip()
        if not stripped:
            if markdown and out["rows"]:
                ended = True
            continue
        if stripped.startswith("```"):
            ended = True
            continue
        is_row = stripped.startswith("|") or "|" in stripped if markdown else ("\t" in line or single)
        if markdown and ended:
            is_row = stripped.startswith("|")
        if is_row and ended:
            out["errors"].append(_err(len(out["rows"]) + 1, "IP", "表格中間斷掉或貼了兩張表：請只貼一張完整的表格"))
            return out
        if not is_row:
            if re.search(_IP, _half(stripped)):   # 表頭之後含 IP 卻不在表格內＝很可能漏掉一列
                out["errors"].append(_err(len(out["rows"]) + 1, "IP", "這一行有 IP、但不在表格裡，不會匯入：%s" % stripped[:60]))
                return out
            ended = True
            continue
        if markdown and _SEPARATOR.match(stripped):
            continue
        n = len(out["rows"]) + 1
        if not markdown and any(c.strip().startswith('"') and c.count('"') % 2 for c in line.split("\t")):
            out["errors"].append(_err(n, "（引號）", "引號沒有閉合（多半是格子裡有換行）：請把那一格改成一行再貼"))
            return out
        cells = split(line)
        if not any(cells):
            continue
        if len(cells) > len(heads) and any(cells[len(heads):]):
            out["errors"].append(_err(n, "（欄數）", "欄數比欄名多（內容裡不能有分隔符號）"))
            return out
        cells = (cells + [""] * len(heads))[:len(heads)]
        row = {}
        for h, v in zip(heads, cells):
            if h in COLUMNS:
                v = v.strip()
                row[h] = "" if v in _BLANK else v
        out["rows"].append(row)
    if not out["rows"]:
        out["errors"].append(_err(None, "IP", "表格只有欄名，沒有任何資料列"))
    return out


def expand_ips(cell: str) -> tuple[list, list]:
    """一格 IP（可區間、可多個）→ (展開後不重複的 IP, 錯誤說明)。規則同清單搜尋（iprange.js）。"""
    s = _half(re.sub(r"(?i)<br\s*/?>", " ", cell or ""))
    s = _JOIN.sub(r"\1-", s)
    ips, errors = [], []

    def ok(ip):
        return all(int(x) <= 255 for x in ip.split("."))
    for t in [x for x in _SPLIT.split(s) if x]:
        m = _RANGE.match(t)
        if m:
            a, b = m.group(1), m.group(2)
            prefix = a[:a.rfind(".") + 1]
            if "." not in b:
                b = prefix + b
            if not ok(a) or not ok(b):
                errors.append("%s（數字超過 255）" % t)
            elif b[:b.rfind(".") + 1] != prefix:
                errors.append("%s（起迄要在同一個網段，只有最後一碼可以不同）" % t)
            elif int(a[len(prefix):]) > int(b[len(prefix):]):
                errors.append("%s（起比迄大）" % t)
            else:
                ips += [prefix + str(i) for i in range(int(a[len(prefix):]), int(b[len(prefix):]) + 1)]
        elif _IP_ONLY.match(t):
            if ok(t):
                ips.append(t)
            else:
                errors.append("%s（數字超過 255）" % t)
        else:
            errors.append("%s（IP 或區間寫法看不懂）" % t)
    return list(dict.fromkeys(ips)), errors


def _progress_key(v: str) -> str:
    return re.sub(r"\s+", "", _half(v or "")).lower()


def parse_progress(v: str) -> tuple[Optional[str], bool]:
    """回 (系統值或 None, 是否要人選)。不認得丟 ValueError。"""
    k = _progress_key(v)
    if not k:
        return None, False
    if k in _AMBIGUOUS:
        return None, True
    for value in _ALLOWED_PROGRESS:
        if k in (_progress_key(value), _progress_key(logic.progress_display(value))):
            return value, False
    if k.startswith("資安已確認"):
        raise ValueError("「資安已確認結案」不能用匯入的，要附證據請到清單上改")
    raise ValueError("處理進度不認得：%s" % v)


def parse(text: str) -> dict:
    """解析＋格式檢查。任何欄名、日期、IP 錯誤都放進 errors（有 errors 就整份不寫入）。"""
    t = split_table(text)
    errors = list(t["errors"])
    rows = []
    for n, r in enumerate(t["rows"], 1):
        ips, bad = expand_ips(r.get("IP", ""))
        for b in bad:
            errors.append(_err(n, "IP", b))
        if not ips and not bad:
            errors.append(_err(n, "IP", "IP 必填"))
        declared = None
        raw = _half(r.get("申請書台數", "")).strip()
        if raw:
            m = re.match(r"^(\d{1,6})\s*台?$", raw)
            if m:
                declared = int(m.group(1))
            else:
                errors.append(_err(n, "申請書台數", "台數看不懂：%s" % raw))
        date = None
        raw = _half(r.get("預計完成日", "")).strip()
        if raw:
            m = _DATE.match(raw)
            try:
                date = dt.date(int(m.group(1)), int(m.group(2)), int(m.group(3))).isoformat() if m else None
            except ValueError:
                date = None
            if date is None:
                errors.append(_err(n, "預計完成日", "日期看不懂（要西元 年/月/日）：%s" % raw))
        progress, ambiguous = None, False
        try:
            progress, ambiguous = parse_progress(r.get("處理進度", ""))
        except ValueError as e:
            errors.append(_err(n, "處理進度", str(e)))
        owner, emp = names.collapse(r.get("負責人", "")), ""
        m = _OWNER_EMP.match(owner)
        if m:
            owner, emp = m.group(1).strip(), m.group(2)
        rows.append({"row": n, "label": r.get("組別", "") or str(n), "ips": ips,
                     "group": re.sub(r"\s+", "", _half(r.get("組別", ""))),
                     "plugins": [x for x in _SPLIT.split(_half(r.get("弱點編號", ""))) if x],
                     "declared": declared, "progress": progress, "ambiguous": ambiguous,
                     "progress_text": r.get("處理進度", ""), "date": date, "owner": owner, "emp": emp,
                     "department": names.collapse(r.get("部門", "")), "reason": (r.get("原因", "") or "").strip()})
    return {"rows": rows, "errors": errors, "unknown_columns": t["unknown_columns"], "todo": t["todo"]}


def group_counts(rows: list) -> dict:
    """列號 → 同組別合起來的台數（W25-F2：AI 常把同一組拆成多列）。沒寫組別的列各自一組。
    各列寫的台數不一致時，一律要人核對（W25-F4）。"""
    groups: dict = {}
    for r in rows:
        # 沒寫組別的鍵跟使用者填的組別分開命名空間，填「#1」不會撞到沒填的第 1 列
        groups.setdefault(("g", r["group"]) if r["group"] else ("r", r["row"]), []).append(r)
    out: dict = {}
    for same in groups.values():
        numbers = [r["declared"] for r in same if r["declared"] is not None]
        g = {"rows": [r["row"] for r in same], "declared": numbers[0] if numbers else None,
             "count": len({ip for r in same for ip in r["ips"]}), "label": same[0]["label"], "note": "",
             "conflict": "、".join(map(str, numbers)) if len(set(numbers)) > 1 else ""}
        if len(same) > 1:
            g["note"] = "組別 %s 拆成第 %s 列，合起來展開 %d 台" % (
                g["label"], "、".join(map(str, g["rows"])), g["count"])
            if g["declared"] is not None and not g["conflict"]:
                g["note"] += "／申請書 %d 台" % g["declared"]
            if len(numbers) > 1 and not g["conflict"] and g["declared"] != g["count"]:
                g["note"] += "。多列都填了申請書台數（%s），請確認是不是各列小計" % "、".join(map(str, numbers))
            if g["conflict"]:
                g["note"] += "。各列寫的申請書台數不一致（%s）" % g["conflict"]
        for n in g["rows"]:
            out[n] = g
    return out


def acked_lines(groups: list) -> list[str]:
    """預覽結果裡「台數不符、已核對」的組 → 稽核文字，每組一筆、用合併後的台數。"""
    out: dict = {}
    for g in groups:
        rows = tuple(g["count_rows"])
        if not g["acked"] or rows in out:
            continue
        name = "第%s列" % "、".join(map(str, rows))
        if len(rows) > 1:
            name += "（組別%s）" % g["label"]
        line = "%s%s申請書%d台／展開%d台" % (name, "" if len(rows) > 1 else " ", g["count_declared"], g["count_total"])
        if g["count_conflict"]:
            line += "（各列寫 %s）" % g["count_conflict"]
        out[rows] = line
    return list(out.values())


def fingerprint_detail(entries: list, done_ids, unfinished, aborted: bool = False) -> dict:
    """套用稽核的指紋欄位（W25-F5／F6／F7）：正常結束與中途出錯共用。一列的每一筆都寫進去了才放 rows
    （重貼時才算匯入過）；其餘放 attempted_rows，只留紀錄、不參與重貼比對。
    unfinished：預覽時就有部分被擋的列指紋（那些筆不在 entries 裡）。"""
    done = set(done_ids)
    left = {e["hash"] for e in entries if e["fid"] not in done} | set(unfinished)
    full = sorted({e["hash"] for e in entries} - left)
    out: dict = {}
    if full:
        out["rows"] = full
    if left:
        out["attempted_rows"] = sorted(left)
    if aborted:
        out["aborted"] = True
    elif left:
        out["partial"] = True
    return out


def row_blocks(group: dict) -> list[tuple]:
    """這一列被暫停或擋下的部分 → [(原因, 筆數或 None＝整列)]。回應訊息與指紋切分都只看這裡（W25-F7）。
    每一筆的結果在 build 裡標好（item["outcome"]）：write 寫入、blocked 被擋、elsewhere 改派他列、skip 不改；
    只有 blocked 算被擋。"""
    out: list = []
    if group["blocked"]:
        out.append((group["blocked"], None))
    else:
        errors: dict = {}
        for item in group["items"]:
            if item["outcome"] == "blocked":
                errors[item["error"]] = errors.get(item["error"], 0) + 1
        out += errors.items()
    if group["no_permission"]:
        out.append(("沒有權限", group["no_permission"]))
    return out


def blocked_rows(groups: list) -> list[dict]:
    """預覽結果裡被暫停或擋下、套用時不會寫入的部分 → [{row, message}]（W25-F6，回應與畫面用）。"""
    out: list = []
    for g in groups:
        row = g["row"]
        for reason, count in row_blocks(g):
            reason = reason.replace("表格第 %d 列：" % row, "")
            out.append({"row": row, "message": "第 %d 列%s被擋（%s），沒有寫入" % (
                row, "" if count is None else "有 %d 筆" % count, reason)})
    return out


def row_hash(r: dict, progress: Optional[str]) -> str:
    v = [sorted(r["ips"]), sorted(r["plugins"]), progress or "", r["date"] or "", r["owner"], r["emp"],
         r["department"], r["reason"]]
    return hashlib.sha1(json.dumps(v, ensure_ascii=False).encode("utf-8")).hexdigest()[:20]


def _earlier_imports(db: Session) -> dict:
    """列指紋 → 最近一次匯入它的 (時間, 帳號)。"""
    out: dict = {}
    for a in db.execute(select(AuditLog).where(AuditLog.action == AUDIT_ACTION).order_by(AuditLog.id)).scalars():
        try:
            hashes = json.loads(a.detail or "{}").get("rows") or []
        except (ValueError, AttributeError):
            continue
        for h in hashes:
            out[h] = (a.at.isoformat(timespec="minutes").replace("T", " "), a.username or "")
    return out


def _last_changes(db: Session, keys: list) -> dict:
    """弱點身分 → 上次修改 (時間, 帳號)。"""
    out: dict = {}
    targets = ["vuln:%s" % k for k in keys]
    for n in range(0, len(targets), 500):
        for a in db.execute(select(AuditLog).where(AuditLog.target.in_(targets[n:n + 500]))
                            .order_by(AuditLog.id)).scalars():
            out[a.target[5:]] = (a.at.isoformat(timespec="minutes").replace("T", " "), a.username or "")
    return out


def _has_note(old: Optional[str], reason: str) -> bool:
    """這段原因是不是已經寫在備註裡了（含轉單附加的「轉單第N號：原因」）。"""
    pat = re.compile(r"^(?:\d{4}-\d{2}-\d{2}\s+)?(?:轉單第\d+號：)?%s$" % re.escape(reason.strip()))
    return any(pat.match(x.strip()) for x in (old or "").splitlines())


def _resolve_owner(db: Session, r: dict, pick: Optional[str], full: bool) -> dict:
    """負責人對名錄。回 {person, group, error, candidates}。"""
    out = {"person": None, "group": False, "error": "", "candidates": []}
    name = r["owner"]
    if not directory.active(db):   # 沒匯入過 AD 名單：自由輸入、不對名錄（跟轉單／批次／單筆同一套，W25-F3）
        return out
    picked = directory.by_pick(db, pick) if pick else None
    g = None if r["emp"] else directory.group_by_name(db, name)
    if g is not None and (picked is None or picked.id == g.id):
        out.update(person=g, group=True)
        return out
    ps = [p for p in directory.persons_by_name(db, name) if p.chinese_name == name]
    if r["emp"]:
        ps = [p for p in ps if (p.employee_id or "") == r["emp"]]
    if len(ps) > 1:
        out["candidates"] = [{"pick_id": "d:%d" % p.id, "department": p.department or p.ad_department or "",
                              "employee_id": directory._mask(p.employee_id, full)} for p in ps]
        if picked is not None:
            ps = [p for p in ps if p.id == picked.id]
    if not ps:
        out["error"] = "名錄查無此人：%s%s。%s" % (name, "（員編 %s）" % r["emp"] if r["emp"] else "",
                                            directory.NOT_FOUND_HINT)
    elif len(ps) > 1:
        out["error"] = "同名多人，請點選是哪一位：%s" % name
    else:
        out["person"] = ps[0]
    return out


def build(db: Session, text: str, choices: dict, rows_by_key: dict, scope_ok: Callable[[list], bool],
          can_transfer: bool, full: bool, reassign_denied: Optional[str] = None, my_emp: str = "") -> dict:
    """算出整份預覽（只讀）。回傳裡 _plan 開頭的欄位給套用端用，不回給瀏覽器。
    reassign_denied＝這個人不能改派時給的說明（W23）；my_emp＝他自己的員編（指定成自己不算改派）。"""
    p = parse(text)
    ch = choices or {}
    out = {"errors": p["errors"], "unknown_columns": p["unknown_columns"], "todo": p["todo"],
           "progress_options": [[v, logic.progress_display(v)] for v in PROGRESS_CHOICES],
           "groups": [], "conflicts": [], "blockers": [], "old_warnings": [], "seen_before": [],
           "same_name": [], "no_mail": [], "expect": {}, "can_apply": False,
           "totals": {"selected": 0, "will_change": 0, "unchanged": 0, "transfers": 0, "no_permission": 0,
                      "hosts": 0},
           "_plan": [], "_unfinished": []}
    if p["errors"]:
        out["blockers"] = ["表格有 %d 個錯誤，整份都不會寫入" % len(p["errors"])]
        return out

    # 主機 IP → 弱點身分
    by_ip: dict = {}
    for key, frows in rows_by_key.items():
        for f in frows:
            for ip in batchedit.host_names(f.host or query.display_host(f)):
                by_ip.setdefault(ip, {})[key] = True
    order = {key: frows[0].id for key, frows in rows_by_key.items()}
    case_of = {c.vuln_key: c for c in db.execute(select(Case)).scalars().all()}
    state_of: dict = {}

    def state(key):
        if key not in state_of:
            state_of[key] = batchedit.state(db, rows_by_key[key][0], case_of.get(key))
        return state_of[key]

    # 每一組：比對到哪些弱點
    matched = []
    for r in p["rows"]:
        keys, missing, no_plugin, denied, closed = {}, [], [], set(), set()
        seen_plugins = set()
        for ip in r["ips"]:
            here = by_ip.get(ip)
            if not here:
                missing.append(ip)
                continue
            hit_plugin = False
            for key in here:
                f = rows_by_key[key][0]
                plugin = str(f.plugin_id or "").strip()
                if r["plugins"] and plugin not in r["plugins"]:
                    continue
                hit_plugin = True
                seen_plugins.add(plugin)
                if not scope_ok(rows_by_key[key]):
                    denied.add(key)
                elif all(x.close_status == logic.CLOSE_DONE for x in rows_by_key[key]):
                    closed.add(key)
                else:
                    keys[key] = True
            if not hit_plugin:
                no_plugin.append(ip)
        matched.append({"keys": sorted(keys, key=order.get), "missing": missing, "no_plugin": no_plugin,
                        "denied": len(denied), "closed": len(closed),
                        "unknown_plugins": [x for x in r["plugins"] if x not in seen_plugins]})

    # 同一筆出現在兩組以上
    where: dict = {}
    for r, m in zip(p["rows"], matched):
        for key in m["keys"]:
            where.setdefault(key, []).append(r["row"])
    assign = {str(k): int(v) for k, v in (ch.get("assign") or {}).items()}

    earlier = _earlier_imports(db)
    last = _last_changes(db, list(where))
    tick = {str(k): bool(v) for k, v in (ch.get("tick") or {}).items()}
    acked = {int(x) for x in (ch.get("ack_count") or [])}
    progress_pick = {str(k): v for k, v in (ch.get("progress") or {}).items()}
    owner_pick = {str(k): v for k, v in (ch.get("owner_pick") or {}).items()}
    known_depts = transfers.allowed_departments(db)
    hosts: set = set()
    unresolved_conflicts = 0
    conflict_seen = set()
    checked: dict = {}   # 同一個轉單目標（人、部門、原因）只查一次名錄與信箱
    seq = 0              # 預覽的固定項次
    checking_names = directory.active(db)
    counts = group_counts(p["rows"])

    for r, m in zip(p["rows"], matched):
        n = r["row"]
        progress = r["progress"]
        need_choice = r["ambiguous"]
        if need_choice and progress_pick.get(str(n)) in PROGRESS_CHOICES:
            progress = progress_pick[str(n)]
        blocked = []
        total = counts[n]
        mismatch = total["declared"] is not None and (total["declared"] != total["count"] or bool(total["conflict"]))
        count_ok = mismatch and bool(acked.intersection(total["rows"]))   # 同組任一列核對過就算
        if mismatch and not count_ok and total["conflict"]:
            blocked.append("台數不符：同組第 %s 列寫的申請書台數不一致（%s），合起來展開是 %d 台。核對後按「已核對，以展開台數為準」" % (
                "、".join(map(str, total["rows"])), total["conflict"], total["count"]))
        elif mismatch and not count_ok:
            blocked.append("台數不符：申請書寫 %d 台，%s展開是 %d 台。核對後按「已核對，以展開台數為準」" % (
                total["declared"], "同組第 %s 列合起來" % "、".join(map(str, total["rows"]))
                if len(total["rows"]) > 1 else "", total["count"]))
        if need_choice and progress is None:
            blocked.append("「%s」看不出是展延、例外還是結案，請選一個" % r["progress_text"])
        if r["department"] and known_depts and r["department"] not in known_depts and any(
                names.collapse(state(k)["department"]) != r["department"] for k in m["keys"]):
            blocked.append("表格第 %d 列：系統沒有「%s」這個部門" % (n, r["department"]))
        who = {"person": None, "group": False, "error": "", "candidates": []}
        # 寫了員編而且跟這筆現在認定的人不同＝同名換人（W23），姓名沒變也要查名錄、套權限
        swapped = {k for k in m["keys"] if checking_names and r["emp"] and r["owner"]
                   and names.collapse(state(k)["owner"]) == r["owner"] and rows_by_key[k][0].owner_emp != r["emp"]}
        renamed = bool(r["owner"]) and (bool(swapped) or any(
            names.collapse(state(k)["owner"]) != r["owner"] for k in m["keys"]))
        moved = bool(r["owner"] and r["department"]) and any(
            names.collapse(state(k)["department"]) != r["department"] for k in m["keys"])
        if renamed or moved:   # 換人，或轉單（同名要能挑、員編要生效）
            who = _resolve_owner(db, r, owner_pick.get(str(n)), full)
            if who["error"] and not renamed and not who["candidates"] and not r["emp"]:
                who["error"] = ""   # 人沒換、名錄也沒有這個名字：照轉單原本的檢查（W26）決定
            if who["error"]:
                blocked.append("表格第 %d 列：%s" % (n, who["error"]))
        h = row_hash(r, progress)
        before_import = earlier.get(h)
        group = {"row": n, "label": r["label"], "ips": r["ips"], "ip_count": len(r["ips"]),
                 "declared": r["declared"], "count_mismatch": mismatch, "acked": count_ok,
                 "count_rows": total["rows"], "count_note": total["note"], "count_declared": total["declared"],
                 "count_total": total["count"], "count_conflict": total["conflict"],
                 "plugins": r["plugins"], "unknown_plugins": m["unknown_plugins"],
                 "missing_hosts": m["missing"], "no_plugin_hosts": m["no_plugin"],
                 "no_permission": m["denied"], "closed_skipped": m["closed"], "hit": len(m["keys"]),
                 "need_progress_choice": need_choice, "progress": progress,
                 "owner_candidates": who["candidates"], "blocked": "；".join(blocked), "items": []}
        out["totals"]["no_permission"] += m["denied"]
        if before_import:
            out["seen_before"].append({"row": n, "at": before_import[0], "by": before_import[1]})
        changed_in_row = 0
        for key in m["keys"]:
            f = rows_by_key[key][0]
            fid = str(f.id)
            before = state(key)
            seq += 1
            item = {"seq": seq, "locked": bool(blocked) or (len(where[key]) > 1 and assign.get(fid) != n),
                    "id": f.id, "host": query.display_host(f), "name": f.name or f.plugin_id,
                    "plugin_id": f.plugin_id, "changes": [], "transfer": False, "error": "", "hints": [],
                    "last_at": (last.get(key) or ("", ""))[0], "last_by": (last.get(key) or ("", ""))[1],
                    "conflict_rows": where[key] if len(where[key]) > 1 else [],
                    "ticked": tick.get(fid, bool(r["plugins"])), "selected": False, "outcome": "skip"}
            group["items"].append(item)
            # 使用者已指定這筆用別列（或都不改）：這一列不寫它是他的選擇，不算被擋
            elsewhere = bool(item["conflict_rows"]) and assign.get(fid) not in (None, n)

            owner = r["owner"] if r["owner"] and (key in swapped or names.collapse(before["owner"]) != r["owner"]) else ""
            dept = r["department"] if r["department"] and names.collapse(before["department"]) != r["department"] else ""
            if owner and not checking_names:
                item["hints"].append(UNCHECKED_OWNER)
            fields = {}
            if progress is not None and progress != (before["status"] or ""):
                fields["progress"] = progress
            if r["date"] and r["date"] != before["target_date"]:
                fields["target_date"] = r["date"]
            target, part = None, {}
            try:
                if dept:
                    if not r["owner"]:
                        raise ValueError("只有部門沒有負責人不能改部門，負責人和部門要兩欄一起填（轉單）")
                    item["transfer"] = True
                    if not can_transfer:
                        raise ValueError("轉單限最高管理員或部門窗口，這筆整筆不會改")
                    if not r["reason"]:
                        raise ValueError("轉單原因必填，請填「原因」欄")
                    if not (who["error"]):
                        person = who["person"]
                        if person is None and checking_names and names.collapse(before["owner"]) != r["owner"]:
                            raise ValueError("名錄查無此人：%s" % r["owner"])
                        pick = "d:%d" % person.id if person is not None else None
                        want = (r["owner"], r["department"], pick, r["reason"])
                        if want not in checked:
                            got = transfers.check_target(db, *want)
                            checked[want] = (got, transfers.no_mail_notice(db, got))
                        target, no_mail = checked[want]
                    part, fields = fields, {}
                    after = batchedit.simulate(db, f, before, part) if part else dict(before)
                    after = dict(after, owner=r["owner"], department=r["department"])
                    after["track_note"] = batchedit.merge_note(before["track_note"], "（轉單）" + r["reason"])
                else:
                    if owner:
                        fields["owner"] = owner
                        person = who["person"]
                        if reassign_denied and (names.collapse(before["owner"]) != owner or r["emp"] not in (f.owner_emp, my_emp)):
                            raise ValueError(reassign_denied)
                        pd = names.collapse(getattr(person, "department", None))
                        if pd and pd != names.collapse(before["department"]):
                            item["hints"].append("新負責人的名錄部門是 %s，這筆弱點的部門是 %s；要一起換請在表格加「部門」欄（轉單）" % (
                                pd, before["department"] or "（未設部門）"))
                        err = transfers.cross_department_error(
                            db, rows_by_key[key], fields, {"person": person, "ok": True})
                        if err:
                            raise ValueError(err)
                    if r["reason"] and not _has_note(before["track_note"], r["reason"]):
                        fields["note"] = r["reason"]
                    mine = batchedit.item_fields(fields, before, "append")
                    after = batchedit.simulate(db, f, before, mine, who["person"] if "owner" in mine else None) if mine else before
            except ValueError as e:
                item["error"] = str(e)
                item["outcome"] = "elsewhere" if elsewhere else "blocked"
                continue
            item["changes"] = batchedit.changes_between(before, after, full)   # 員編遮罩同批次預檢
            if item["changes"]:
                changed_in_row += 1

            if item["conflict_rows"]:
                pick = assign.get(fid)
                if pick is None and key not in conflict_seen:
                    unresolved_conflicts += 1
                    out["conflicts"].append({"id": f.id, "host": item["host"], "name": item["name"],
                                             "rows": where[key], "pick": None})
                elif pick is not None and key not in conflict_seen:
                    out["conflicts"].append({"id": f.id, "host": item["host"], "name": item["name"],
                                             "rows": where[key], "pick": pick})
                conflict_seen.add(key)
                if pick != n:
                    item["outcome"] = "elsewhere" if elsewhere else "skip"
                    continue
            if blocked or not item["ticked"]:
                item["outcome"] = "blocked" if blocked else "skip"
                continue
            item["selected"] = True
            out["totals"]["selected"] += 1
            if not item["changes"]:
                out["totals"]["unchanged"] += 1
                continue
            item["outcome"] = "write"
            out["totals"]["will_change"] += 1
            hosts.update(batchedit.host_names(item["host"]))
            out["expect"][fid] = batchedit.sig(before)
            if before_import:
                out["old_warnings"].append({"row": n, "host": item["host"], "name": item["name"],
                                            "at": before_import[0], "by": before_import[1]})
            entry = {"row": n, "hash": h, "fid": f.id, "key": key, "transfer": item["transfer"], "fields": fields,
                     "part": part, "owner": r["owner"], "department": r["department"], "reason": r["reason"],
                     "pick": None, "person_id": None if who["group"] else getattr(who["person"], "id", None)}
            if who["person"] is not None:
                entry["pick"] = "d:%d" % who["person"].id
            out["_plan"].append(entry)
            if item["transfer"]:
                out["totals"]["transfers"] += 1
                if target:
                    if target["warning"] and target["warning"] not in out["same_name"]:
                        out["same_name"].append(target["warning"])
                    if no_mail and no_mail not in out["no_mail"]:
                        out["no_mail"].append(no_mail)
        out["groups"].append(group)
        if row_blocks(group):
            out["_unfinished"].append(h)

    out["totals"]["hosts"] = len(hosts)
    blockers = out["blockers"]
    if out["unknown_columns"] and not ch.get("ack_unknown"):
        blockers.append("有不認得的欄位（這欄不會匯入）：%s。確認後勾「我知道」，或改掉欄名重貼" % "、".join(out["unknown_columns"]))
    if out["todo"] and not ch.get("ack_todo"):
        blockers.append("AI 列了「要你確認」的項目，請先處理完再勾選確認")
    if unresolved_conflicts:
        blockers.append("有 %d 筆同時出現在兩組以上，請選要用哪一組" % unresolved_conflicts)
    if out["old_warnings"] and not ch.get("ack_old"):
        blockers.append("這份裡有 %d 筆跟之前匯入過的內容相同、但之後又被更新過：可能貼到舊的那份，確認後才能套用" % len(out["old_warnings"]))
    if out["same_name"] and not ch.get("ack_same_name"):
        blockers.append("有同名的人，確認後才能轉單")
    if out["totals"]["selected"] > batchedit.MAX_ITEMS:
        blockers.append(batchedit.too_many_message(out["totals"]["selected"]))
    out["can_apply"] = not blockers and out["totals"]["will_change"] > 0
    return out
