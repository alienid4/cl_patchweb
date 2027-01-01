"""W32-D：操作紀錄每一種動作都要有中文名稱（畫面不可出現英文代碼）。"""
from __future__ import annotations

import pathlib
import re

from webvuln import main

SRC = pathlib.Path(main.__file__).parent
PATTERNS = (r'action="([a-z][a-z_]+)"', r'_ACTION = "([a-z][a-z_]+)"', r'_audit\(db, [^,]+, "([a-z]+_[a-z_]+)"',
            r'_audit\(\s*db, "系統", "([a-z_]+)"', r'_fb_write\(db, who, request, run, "([a-z_]+)"',
            r'"(auto_mail_missed)"')


def _codes() -> set:
    out = set()
    for p in SRC.glob("*.py"):
        if p.name == "feedback.py":   # 那裡的 action 是意見回饋自己的事件表，不是操作紀錄
            continue
        s = p.read_text(encoding="utf-8")
        for pat in PATTERNS:
            out |= set(re.findall(pat, s))
    return out


def test_every_audit_action_has_a_chinese_name():
    codes = _codes()
    assert {"owner_follow_source", "owner_follow_restored", "role_grant", "feedback_add", "import"} <= codes
    assert not sorted(codes - set(main._ACTION_LABEL))
