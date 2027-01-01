"""W32-B：停用負責人不改寄同名另一人、寄信名單排除名錄停用、降版不用 DROP COLUMN、
寄送筆數不重複計算、待指定／角色表的項次與排序。全程假 SMTP，不寄信。"""
from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
import uuid
from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from test_p18_c_auto_mail import FakeSMTP, smtp  # noqa: F401 - fixture
from webvuln import appsettings, automail, config, identity, mailer, security
from webvuln.models import DirectoryEntry, Finding, User

A, B = "甲部", "乙部"
APP = Path(__file__).resolve().parents[1]
CFG = {"enabled": True, "smtp_host": "relay.test", "from_default": "sys@corp.test"}


def _person(db, emp, name, dept=A, enabled=True):
    db.add(DirectoryEntry(kind="person", employee_id=emp, chinese_name=name, display_name=name, department=dept,
                          email="%s@corp.test" % emp.lower(), enabled=enabled, source="ad_import"))


def _user(db, username, name, emp=None, dept=A, role=config.ROLE_USER, **kw):
    u = User(username=username, display_name=name, department=dept, role=role, is_active=True,
             email="%s@corp.test" % username.lower(), employee_id=emp, **kw)
    db.add(u)
    return u


def _disable(db, emp):
    db.execute(DirectoryEntry.__table__.update().where(DirectoryEntry.employee_id == emp).values(enabled=False))
    db.commit()
    identity.refresh(db)


def _import(client, *owners):
    rows = [dict(sheet_key="1-s", plugin_id="p%d" % i, name="弱點%d" % i, host="h%d" % i, severity="High",
                 owner=o, department=A, remediation_due="2020-01-01", close_status="未結案")
            for i, o in enumerate(owners)]
    assert client.post("/api/import", json={"source_file": "t.xlsx", "findings": rows}).status_code == 200
    return {f["host"]: f["id"] for f in client.get("/api/findings").json()}


def _pick(client, db, finding_id, emp, owner="王一"):
    e = db.execute(select(DirectoryEntry).where(DirectoryEntry.employee_id == emp)).scalar_one()
    r = client.post("/api/findings/%d/overlay" % finding_id,
                    json={"set_owner": True, "owner": owner, "owner_pick": "d:%d" % e.id})
    assert r.status_code == 200, r.text


@pytest.fixture
def twins(client, session):
    """同名兩人（E1、E2 都在甲部、都有帳號，帳號帶主管信箱）＋本部門窗口。"""
    for emp in ("E1", "E2"):
        _person(session, emp, "王一")
        _user(session, emp, "王一", emp, manager_email="boss-%s@corp.test" % emp.lower())
    _person(session, "E9", "窗口甲")
    _user(session, "E9", "窗口甲", "E9", role=config.ROLE_DEPT_ADMIN)
    session.commit()
    return session


# ── a. 停用的負責人不改寄同名另一人 ──
def _assert_to_window(r):
    assert r["to"] == ["e9@corp.test"] and r["mode"] == "fallback", r
    assert "停用" in r["reason"] and r["ident"]["manager_email"] is None


def test_disabled_owner_with_emp_goes_to_window(client, twins):
    ids = _import(client, "王一")
    _pick(client, twins, ids["h0"], "E1")
    _disable(twins, "E1")
    assert twins.execute(select(Finding.owner_emp)).scalar_one() == "E1"
    _assert_to_window(mailer.resolve_recipients(twins, "王一", A, CFG, emp="E1"))
    plan = mailer.build_plan(twins, CFG)                       # 手動催辦與預覽
    assert [p["to_list"] for p in plan] == [["e9@corp.test"]]
    assert mailer.build_sample(twins, CFG)["to"] == "e9@corp.test"
    st = dict(automail.get_settings(twins), departments=[
        {"department": A, "enabled": True, "send_dunning": True, "send_inventory": False}])
    jobs = automail.build_jobs(twins, st, CFG, automail.dt.date.today())   # 自動催辦與主管副本
    assert [(j["to"], j["cc"]) for j in jobs] == [(["e9@corp.test"], [])]


def test_disabled_owner_without_other_window_is_skipped(client, session):
    for emp in ("E1", "E2"):
        _person(session, emp, "王一")
        _user(session, emp, "王一", emp)
    session.commit()
    _disable(session, "E1")
    r = mailer.resolve_recipients(session, "王一", A, CFG, emp="E1")
    assert r["to"] == [] and r["mode"] == "skip" and "停用" in r["reason"]


def test_undetermined_same_name_stays_undetermined_after_one_disabled(client, twins):
    _disable(twins, "E1")
    r = mailer.resolve_recipients(twins, "王一", A, CFG)       # 認不出是哪一位（沒有員編）
    assert r["to"] == ["e9@corp.test"] and r["ident"]["status"] == "conflict", r


def test_disabled_picked_owner_shows_in_admin_todo(client, twins, monkeypatch):
    ids = _import(client, "王一")
    _pick(client, twins, ids["h0"], "E1")
    security.create_user(twins, "su", "pw12345", role="super_admin", display_name="大管")
    _disable(twins, "E1")
    monkeypatch.setattr(config, "NO_AUTH", False)
    client.cookies.clear()
    assert client.post("/api/login", json={"username": "su", "password": "pw12345"}).status_code == 200
    items = client.get("/api/roles/unresolved").json()["items"]
    assert [(x["finding_id"], x["owner_disabled"], [c["employee_id"] for c in x["candidates"]]) for x in items] == [
        (ids["h0"], True, ["E2"])]
    assert client.get("/api/me").json()["todo"]["unresolved"] == 1
    assert client.post("/api/roles/unresolved/assign",
                       json={"finding_id": ids["h0"], "employee_id": "E2"}).status_code == 200
    assert client.get("/api/roles/unresolved").json()["items"] == []


def test_manual_send_with_both_same_name_owners_in_one_plan(client, twins, smtp):
    """同名兩位各自指定了列：兩封各寄各的，不可互相蓋掉或整批失敗。"""
    ids = _import(client, "王一", "王一")
    _pick(client, twins, ids["h0"], "E1")
    _pick(client, twins, ids["h1"], "E2")
    appsettings.set_email_config(twins, CFG)
    out = mailer.send_plan(twins, CFG, None)
    assert out["sent"] == 2 and out["failed"] == 0, out
    assert sorted(d["to"] for d in out["details"]) == ["e1@corp.test", "e2@corp.test"]
    assert {d["owner"] for d in out["details"]} == {"王一"}


# ── b. 寄信名單排除名錄停用 ──
def test_dept_admin_email_and_weekly_skip_directory_disabled(session, smtp):
    for emp, name in (("E8", "舊窗口"), ("E9", "新窗口")):
        _person(session, emp, name)
        _user(session, emp, name, emp, role=config.ROLE_DEPT_ADMIN, weekly_report=True)
    session.commit()
    _disable(session, "E8")
    assert mailer._dept_admin_email(session, A) == "e9@corp.test"
    out = mailer.send_weekly(session, CFG)
    got = {d["owner"]: (d["status"], d["error"]) for d in out["details"]}
    assert got["舊窗口"] == ("skip", "名錄顯示已停用") and got["新窗口"][0] == "ok"
    assert out["sent"] == 1 and out["skipped"] == 1


# ── c. 降版 ──
def _alembic(url, code):
    script = ("import sys,os; sys.path.pop(0); app=sys.argv[1]; sys.path.insert(1, app)\n"
              "from alembic import command; from alembic.config import Config\n"
              "from sqlalchemy import event; from sqlalchemy.engine import Engine\n"
              "def _no_drop(conn, cur, stmt, *a):\n"
              "    if 'DROP COLUMN' in stmt.upper(): raise SystemExit('舊版 SQLite 不支援：' + stmt)\n"
              "event.listen(Engine, 'before_cursor_execute', _no_drop)\n"
              "c = Config(); c.set_main_option('script_location', os.path.join(app, 'alembic'))\n" + code)
    p = subprocess.run([sys.executable, "-c", script, str(APP)], env=dict(os.environ, WEBVULN_DB_URL=url),
                       capture_output=True, encoding="utf-8", errors="replace")
    assert p.returncode == 0, p.stderr[-3000:]


def _shape(path):
    con = sqlite3.connect(path)
    try:
        cols = {t: [r[1] for r in con.execute("pragma table_info(%s)" % t)] for t in ("finding", "case_overlay")}
        idx = sorted(r[0] for r in con.execute(
            "select name from sqlite_master where type='index' and tbl_name in ('finding','case_overlay')"))
        rows = {t: con.execute("select count(*) from %s" % t).fetchone()[0]
                for t in ("finding", "case_overlay", "import_batch")}
        return cols, idx, rows
    finally:
        con.close()


def test_downgrade_works_on_old_sqlite_and_keeps_data(tmp_path):
    probe = subprocess.run([sys.executable, "-c", "import sys; sys.path.pop(0); import alembic.config"],
                           capture_output=True)
    if probe.returncode:
        pytest.skip("這個 Python 沒裝 alembic")
    path = tmp_path / "m.db"
    url = "sqlite:///" + path.as_posix()
    _alembic(url, "command.upgrade(c, 'head')")
    con = sqlite3.connect(path)
    con.execute("insert into import_batch (id, imported_at, is_latest, row_count) values (1, '2026-01-01', 1, 2)")
    for i in (1, 2):
        cols = [r for r in con.execute("pragma table_info(finding)") if r[3] and r[4] is None and r[1] != "id"]
        vals = {r[1]: 1 if r[1] == "batch_id" else "x%d" % i for r in cols}
        vals.update(batch_id=1, owner_emp="E%d" % i)
        con.execute("insert into finding (%s) values (%s)" % (",".join(vals), ",".join("?" * len(vals))),
                    list(vals.values()))
    con.commit()
    con.close()
    before = _shape(path)
    _alembic(url, "command.downgrade(c, '9a32a0cfd7be')")
    cols, idx, rows = _shape(path)
    assert "owner_emp" not in cols["finding"] and "owner_emp_for" not in cols["case_overlay"]
    assert rows == before[2] and idx == [i for i in before[1] if i != "ix_finding_owner_emp"]
    _alembic(url, "command.upgrade(c, 'head')")
    after = _shape(path)
    assert (sorted(after[0]["finding"]), after[1], after[2]) == (sorted(before[0]["finding"]), before[1], before[2])
    _alembic(url, "command.downgrade(c, 'base')")


# ── d. 筆數不重複計算 ──
def test_counts_do_not_double_count_partial():
    sts = ["ok", "partial", "partial", "failed", "skip", "pending", "uncertain", "confirmed"]
    n = automail._tally(sts, False)
    assert (n["failed"], n["partial"]) == (1, 2)
    assert sum(n.values()) == len(sts)
    rows = [type("R", (), {"item_key": "甲部｜dunning｜%d" % i, "status": s}) for i, s in enumerate(sts)]
    k = automail._by_dept(rows)["甲部"]["dunning"]
    assert k == {"sent": 2, "failed": 1, "partial": 2, "skipped": 1}


# ── d／e. 畫面（node 實跑 webext.js 原始函式）──
def _front():
    import shutil
    if not shutil.which("node"):
        pytest.skip("沒有 node")
    import test_p18_e_frontend as fe
    return fe


def test_front_counts_keep_partial_separate():
    out = _front()._run("", """
      var j = { sent: 2, partial: 1, failed: 1, skipped: 0, pending: 0, uncertain: 0 };
      done({ counts: mailCounts(j), normal: mailNormal(j), color: mailHead({ run_status: 'done', partial: 1 }, '').color });""")
    assert out == {"counts": "已寄 3、未寄 1、不確定 0", "normal": "寄出 2　略過 0　失敗 1　部分被拒 1",
                   "color": "#c0392b"}


def test_front_unresolved_table_has_numbers_and_sorting():
    fe = _front()
    screen = fe._cut("  function unresolvedSection(", "  // 依角色決定首頁")
    out = fe._run(screen, """
      var sorted = 0; makeSortable = function () { sorted++; };
      var it = { finding_id: 1, sheet_key: 's', host: 'h', name: 'n', owner: '王一', department: '甲部',
                 close_status: '未結案', candidates: [], owner_disabled: true };
      var box = unresolvedSection([it, Object.assign({}, it, { owner_disabled: false })], null);
      var head = find(box, function (x) { return x.tag === 'thead'; }), body = find(box, function (x) { return x.tag === 'tbody'; });
      done({ sorted: sorted, head: head.kids[0].kids[0].text,
             rows: body.kids.map(function (r) { return [r.kids[0].text, r.kids[4].text]; }) });""")
    assert out == {"sorted": 1, "head": "項次", "rows": [["1", "王一（原指定者名錄已停用）"], ["2", "王一"]]}
