"""W23-M-F1：整批復原也要看改派權（負責人／部門）；沒設部門的部門窗口不能催辦寄信（P20）。"""
import pytest
from sqlalchemy import select

from webvuln import config, roles
from webvuln.models import User
from test_w23_review3 import A, B, account, factory, finding, login
from test_w23_merge import E4, EW, IP2, _apply, _paste, world  # noqa: F401

E9 = "EMPAD0009"
DENIED = "負責人和部門只有部門窗口或弱點管理員能改"
NO_DEPT = "你的帳號沒有設定部門，請找管理員設定"
NONE = (None, "")   # 追蹤備註、處理進度都還原成沒填


def _person_pick(engine, emp):
    from webvuln.models import DirectoryEntry
    with factory(engine)() as s:
        return "d:%d" % s.execute(select(DirectoryEntry.id).where(DirectoryEntry.employee_id == emp)).scalar_one()


def _state(engine):
    from webvuln import cases
    from webvuln.models import Case
    f = finding(engine, "p2")
    with factory(engine)() as s:
        c = s.execute(select(Case).where(Case.vuln_key == cases.key_str(f))).scalar_one()
        return f.owner, f.owner_emp, (c.track_note, c.status or "")


def _role(engine, username, role, grant=False):
    with factory(engine)() as s:
        u = s.execute(select(User).where(User.username == username)).scalar_one()
        (roles.grant if grant else roles.revoke)(s, "boss", u, role)
        s.commit()
        return config.canon_role(u.role)


def _bulk(client, engine, emp, name, **extra):
    body = dict({"ids": [finding(engine, "p2").id], "set_owner": True, "owner": name,
                 "owner_pick": _person_pick(engine, emp), "set_note": True, "note": "批次備註"}, **extra)
    r = client.post("/api/findings/bulk-overlay", json=body)
    assert r.status_code == 200 and r.json()["changed"] == 1, r.text
    return r.json()["batch_no"]


def _undo(client, no):
    r = client.post("/api/batch-edits/%d/undo" % no)
    assert r.status_code == 200, r.text
    return r.json()


def _demoted_batch(client, engine, route):
    """做批次（負責人改成自己＋備註）→ 撤角色成一般使用者。回 (批次號, 帳號, 員編, 姓名, 撤掉的角色)。"""
    if route == "admin":
        from test_w23_review3 import person
        with factory(engine)() as s:
            person(s, E9, "乙管理", A)
            s.commit()
            account(s, "boss2", "super_admin", name="乙管理", emp=E9)
        who, emp, name, role = "boss2", E9, "乙管理", roles.ADMIN
    else:
        who, emp, name, role = "win", EW, "甲窗口", roles.WINDOW
    login(client, who)
    if route == "paste":
        text = "IP\t弱點編號\t負責人\t處理進度\n%s\tp2\t甲窗口(%s)\t處理中" % (IP2, EW)
        out = _apply(client, text, _paste(client, text))
        assert out["changed"] == 1, out
        no = out["batch_no"]
    else:
        no = _bulk(client, engine, emp, name)
    assert _state(engine)[:2] == (name, emp) and _state(engine)[2] != NONE
    assert _role(engine, who, role) == config.ROLE_USER
    login(client, who)
    return no, who, emp, name, role


@pytest.mark.parametrize("route", ["window", "admin", "paste"])
def test_demoted_undo_keeps_owner_but_reverts_other_fields(client, world, route):
    no, who, emp, name, role = _demoted_batch(client, world, route)
    # 對照：直接改負責人本來就被擋
    r = client.post("/api/findings/%d/overlay" % finding(world, "p2").id, json={"set_owner": True, "owner": "李四"})
    assert r.status_code == 403
    out = _undo(client, no)
    assert out["reverted"] == 0 and [k["reason"] for k in out["kept"]] == [DENIED], out
    assert _state(world) == (name, emp, NONE)   # 備註／進度復原了，負責人沒動
    item = client.get("/api/batch-edits/%d" % no).json()["items"][0]
    assert item["status"] == "部分復原：" + DENIED
    # 再按一次：原因不變（不可以因為自己剛還原的備註，變成「之後又被改過」）
    assert [k["reason"] for k in _undo(client, no)["kept"]] == [DENIED]
    # 角色恢復後再按一次，負責人要能收得回來
    if route == "admin":
        with factory(world)() as s:
            roles.grant(s, "boss", s.execute(select(User).where(User.username == who)).scalar_one(), role,
                        None, "A-2", "恢復")
            s.commit()
    else:
        _role(world, who, role, grant=True)
    login(client, who)
    out = _undo(client, no)
    assert out["reverted"] == 1 and out["kept"] == [], out
    assert _state(world) == ("李四", E4, NONE)


def test_window_still_allowed_undo_restores_all(client, world):
    login(client, "win")
    no = _bulk(client, world, EW, "甲窗口")
    assert _undo(client, no) == {"no": no, "reverted": 1, "kept": []}
    assert _state(world) == ("李四", E4, NONE)


def test_demoted_undo_of_old_batch_with_department_change(client, world):
    """升版前的批次（當時批次修改可以改部門）：沒有改派權，部門不動。現在的入口改不了部門，直接改紀錄模擬。"""
    from webvuln import cases
    from webvuln.models import BatchEditItem, Case, Finding
    login(client, "win")
    no = _bulk(client, world, EW, "甲窗口")
    with factory(world)() as s:
        it = s.execute(select(BatchEditItem).where(BatchEditItem.batch_edit_id == no)).scalar_one()
        it.after = dict(it.after, department_override=B, department=B)
        c = s.execute(select(Case).where(Case.vuln_key == it.vuln_key)).scalar_one()
        c.department_override = c.department = B
        s.get(Finding, finding(world, "p2").id).department = B
        s.commit()
    _role(world, "win", roles.WINDOW)
    login(client, "win")
    out = _undo(client, no)
    assert out["reverted"] == 0 and [k["reason"] for k in out["kept"]] == [DENIED], out
    assert finding(world, "p2").department == B and _state(world) == ("甲窗口", EW, NONE)


# ── P20 ──
@pytest.mark.parametrize("dept", [None, "   "])
def test_window_without_department_cannot_preview_or_send(client, world, dept):
    with factory(world)() as s:
        account(s, "nodept", "dept_admin", dept=dept)
    login(client, "nodept")
    for r in (client.get("/api/send-reminders/preview"),
              client.get("/api/send-reminders/preview", params={"department": A}),
              client.get("/api/send-reminders/sample"),
              client.post("/api/send-reminders", json={})):
        assert r.status_code == 403 and r.json()["detail"] == NO_DEPT, r.text
    from fastapi import HTTPException
    from webvuln import main
    with factory(world)() as s:
        u = s.execute(select(User).where(User.username == "nodept")).scalar_one()
        with pytest.raises(HTTPException) as e:
            main._require_send_role(u, s)
        assert (e.value.status_code, e.value.detail) == (403, NO_DEPT)
