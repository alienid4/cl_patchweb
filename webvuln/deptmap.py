"""AD 部門 → Excel 部門短名自動對應（V2.112）。

AD 的 department 長這樣：「資訊管理處資訊架構部(6110000)」；資安 Excel（Finding.department）用「資訊架構部」。
部門窗口、看得到的範圍都要求部門名完全相同，所以 AD 帶進來的長名永遠對不上。

規則（map_ad_department）：
  · 正規化：去頭尾空白、拿掉結尾的代碼括號（半形 () 或全形（）），空白全部拿掉
  · 已知部門＝最新一批弱點的部門（去重、非空）＋自動寄信設定裡的部門
  · 正規化後 == 某部門，或以某部門結尾 → 候選；取最長的；同長度有兩個不同的 → 多於一個（不對應）
  · 都沒有 → 對不到
寫入規則（apply_department）：原始 AD 值一律存 ad_department；department 只在「空白」或「上次也是自動對應」時才改，
  手填（manual）或來源不明的既有部門一律不動。只改部門，不會自動給「部門窗口」角色。
"""
from __future__ import annotations

import re
from typing import Iterable, Optional

from sqlalchemy import select
from sqlalchemy.orm import Session

SRC_AUTO = "ad_auto"
SRC_MANUAL = "manual"
_TRAIL_CODE = re.compile(r"\s*[(（][^()（）]*[)）]\s*$")
_WS = re.compile(r"[\s　﻿]+")


def norm_dept(s) -> str:
    t = _WS.sub(" ", "" if s is None else str(s)).strip()
    while True:
        t2 = _TRAIL_CODE.sub("", t)
        if t2 == t:
            break
        t = t2
    return _WS.sub("", t)


def map_detail(ad_dept, known: Iterable[str]) -> dict:
    """回 {raw, normalized, mapped, reason, candidates}。"""
    n = norm_dept(ad_dept)
    out = {"raw": "" if ad_dept is None else str(ad_dept).strip(), "normalized": n, "mapped": None,
           "reason": "", "candidates": []}
    if not n:
        out["reason"] = "AD 部門空白"
        return out
    cands: dict[str, str] = {}   # 原字串 → 正規化；同長度兩個不同原字串（如「營運部」「營運部（舊）」）＝多於一個
    for d in known or []:
        orig = str(d).strip()
        dn = norm_dept(orig)
        if dn and (n == dn or n.endswith(dn)):
            cands[orig] = dn
    if not cands:
        out["reason"] = "對不到"
        return out
    longest = max(len(v) for v in cands.values())
    top = sorted(k for k, v in cands.items() if len(v) == longest)
    out["candidates"] = sorted(cands, key=lambda k: (-len(cands[k]), k))
    if len(top) > 1:
        out["reason"] = "多於一個"
        return out
    out["mapped"], out["reason"] = top[0], ("相同" if norm_dept(top[0]) == n else "結尾相符")
    return out


def map_ad_department(ad_dept, known: Iterable[str]) -> tuple[Optional[str], str]:
    d = map_detail(ad_dept, known)
    return d["mapped"], d["reason"]


def known_departments(db: Session) -> list[str]:
    from .models import Finding
    from .query import latest_batch
    out = set()
    b = latest_batch(db)
    if b:
        for (d,) in db.execute(select(Finding.department).where(Finding.batch_id == b.id).distinct()).all():
            if d and str(d).strip():
                out.add(str(d).strip())
    try:
        from . import automail
        for ent in automail.get_settings(db).get("departments") or []:
            nm = (ent.get("department") or "").strip()
            if nm:
                out.add(nm)
    except Exception:  # noqa: BLE001 - 設定讀不到不影響對應
        pass
    return sorted(out)


def apply_department(u, ad_dept, known: Iterable[str]) -> Optional[str]:
    """存原始 AD 部門；department 空白或上次是自動對應才改成對應結果。回寫入的部門（沒改回 None）。"""
    raw = ("" if ad_dept is None else str(ad_dept)).strip()
    u.ad_department = raw or None
    if (u.department or "").strip() and u.department_source != SRC_AUTO:
        return None   # 手填或來源不明 → 不動
    mapped, _ = map_ad_department(raw, known)
    if mapped and mapped != u.department:
        u.department = mapped
        u.department_source = SRC_AUTO
        return mapped
    if mapped:
        u.department_source = SRC_AUTO
    return None


def looks_like_ad_long_name(s) -> bool:
    t = ("" if s is None else str(s)).strip()
    return bool(t) and bool(_TRAIL_CODE.search(t))


def cleanup_legacy(db: Session) -> int:
    """一次性清理（V2.112，開機時跑，冪等）：舊版 AD 登入把 AD 長名直接寫進 department（來源不明）。
    來源不明、且部門＝自己的原始 AD 部門或長得像 AD 長名（結尾有代碼括號）→ 當成自動：對得到就改成短名（ad_auto），
    對不到就不動。V2.112 以後在帳號與權限手填的（manual）一律不碰。回改了幾筆。"""
    from .models import User
    known = None
    n = 0
    for u in db.execute(select(User).where(User.department_source.is_(None))).scalars().all():
        dep = (u.department or "").strip()
        if not dep:
            continue
        if not (dep == (u.ad_department or "").strip() or looks_like_ad_long_name(dep)):
            continue
        if known is None:
            known = known_departments(db)
        mapped, _ = map_ad_department(dep, known)
        if not mapped:
            continue
        u.ad_department = u.ad_department or dep
        u.department = mapped
        u.department_source = SRC_AUTO
        n += 1
    if n:
        db.commit()
    return n
