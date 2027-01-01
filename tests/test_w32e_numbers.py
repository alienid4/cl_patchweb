"""W32-E 低2：換人不算解決；同一人在比較表、趨勢、週變化的上次數字一致。"""
from __future__ import annotations

from webvuln import access, changes, query

from test_w32e_pins import _one, _start


def _numbers(s, name):
    t = query.VIEW_SCOPE.set(access.Scope(name=name))
    try:
        m = next(m for m in changes.compare(s)["metrics"] if m["key"] == "unresolved")
        tr = query.trend(s)
        ch = query.weekly_report(s)["change"]
        return (m["prev"], m["cur"], tr[-2]["open"], tr[-1]["open"], ch["prev"], ch["now"],
                ch["new"], ch["resolved"], ch["moved_in"], ch["moved_out"])
    finally:
        query.VIEW_SCOPE.reset(t)


def test_owner_change_is_not_resolved_and_numbers_agree(session):
    _start(session)
    _one(session, "某乙")
    assert _numbers(session, "某甲") == (1, 0, 1, 0, 1, 0, 0, 0, 0, 1)
    assert _numbers(session, "某乙") == (0, 1, 0, 1, 0, 1, 0, 0, 1, 0)
    assert _numbers(session, "DBA") == (1, 1, 1, 1, 1, 1, 0, 0, 0, 0)
    got = changes.compare(session)
    ev = {e["key"]: e["n"] for e in got["events"]}
    assert ev["owner_changed"] == 1 and got["equation"]["ok"]
