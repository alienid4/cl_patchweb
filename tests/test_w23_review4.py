"""W23-F4：第三輪覆檢（Antigravity）2 高 2 中的重現測試＋員編單一入口防護。"""
import ast
import pathlib

import pytest
from sqlalchemy import select

from webvuln import access, appsettings, automail, casebackup, config, roles
from webvuln.db import init_db
from webvuln.models import Case, DirectoryEntry, Finding, ImportBatch, User
from test_w23_review3 import A, B, account, factory, finding, imp, login, person, row


def _two(client, engine, monkeypatch, dept2=A):
    """兩位同名「王小明」＋管理員；回名錄 id。"""
    with factory(engine)() as s:
        es = {emp: person(s, emp, "王小明", dep) for emp, dep in (("E1", A), ("E2", dept2))}
        from webvuln import directory
        g = DirectoryEntry(kind="group", chinese_name="資安群組", group_key=directory.group_key("資安群組"), display_name="資安群組", email="sec@x.tw", department=A, enabled=True,
                           source="manual")
        s.add(g)
        s.commit()
        ids = {k: "d:%d" % v.id for k, v in es.items()}
        ids["G"] = "d:%d" % g.id
        account(s, "boss", "super_admin")
    imp(client, [row(1, "王小明")])
    monkeypatch.setattr(config, "NO_AUTH", False)
    login(client, "boss")
    return ids


def _overlay(client, engine, **body):
    r = client.post("/api/findings/%d/overlay" % finding(engine).id, json=body)
    assert r.status_code == 200, r.text


def _case_emp(engine):
    with factory(engine)() as s:
        return s.execute(select(Case.owner_emp).where(Case.host == "h1")).scalar_one()


def _transfer(client, engine, pick, owner="王小明", dept=A):
    body = {"ids": [finding(engine).id], "owner": owner, "owner_pick": pick, "department": dept, "reason": "換人",
            "confirm_same_name": True}
    pre = client.post("/api/transfers/preview", json=body)
    assert pre.status_code == 200, pre.text
    r = client.post("/api/transfers", json=dict(body, expect=pre.json()["expect"]))
    assert r.status_code == 200 and r.json()["changed"] == 1, r.text
    return r.json()["transfer_no"]


# ── 二-1 ──
def test_second_bulk_between_same_names_undo_restores(client, engine, monkeypatch):
    ids = _two(client, engine, monkeypatch)
    _overlay(client, engine, set_owner=True, owner="王小明", owner_pick=ids["E1"])
    r = client.post("/api/findings/bulk-overlay", json={"ids": [finding(engine).id], "set_owner": True,
                                                        "owner": "王小明", "owner_pick": ids["E2"]})
    assert r.status_code == 200 and finding(engine).owner_emp == "E2", r.text
    u = client.post("/api/batch-edits/%d/undo" % r.json()["batch_no"])
    assert u.status_code == 200 and u.json()["reverted"] == 1, u.text
    assert (finding(engine).owner_emp, _case_emp(engine)) == ("E1", "E1")


def test_clearing_override_clears_emp(client, engine, monkeypatch):
    ids = _two(client, engine, monkeypatch)
    _overlay(client, engine, set_owner=True, owner="王小明", owner_pick=ids["E1"])
    _overlay(client, engine, set_owner=True, owner="")
    assert (finding(engine).owner_emp, _case_emp(engine)) == (None, None)


def test_saving_unchanged_owner_keeps_emp(client, engine, monkeypatch):
    ids = _two(client, engine, monkeypatch)
    _overlay(client, engine, set_owner=True, owner="王小明", owner_pick=ids["E1"])
    _overlay(client, engine, set_owner=True, owner="王小明", set_note=True, note="只改備註")
    assert finding(engine).owner_emp == "E1"


def test_group_mailbox_clears_old_emp(client, engine, monkeypatch):
    ids = _two(client, engine, monkeypatch)
    _overlay(client, engine, set_owner=True, owner="王小明", owner_pick=ids["E1"])
    _overlay(client, engine, set_owner=True, owner="資安群組", owner_pick=ids["G"])
    assert (finding(engine).owner_emp, _case_emp(engine)) == (None, None)


def test_transfer_without_emp_to_other_department_clears_emp(client, engine, monkeypatch):
    with factory(engine)() as s:
        account(s, "boss", "super_admin")
    imp(client, [row(1, "王小明"), row(2, "別人", B)])
    with factory(engine)() as s:     # 名錄沒啟用：先前指定過 E1
        from webvuln import cases, identity
        identity.pick(s, {cases.key_str(s.execute(select(Finding).where(Finding.plugin_id == "p1")).scalar_one())},
                      type("P", (), {"employee_id": "E1", "chinese_name": "王小明"})())
        s.commit()
    assert finding(engine).owner_emp == "E1"
    monkeypatch.setattr(config, "NO_AUTH", False)
    login(client, "boss")
    _transfer(client, engine, None, dept=B)
    assert (finding(engine).owner_emp, _case_emp(engine)) == (None, None)


def test_same_department_same_name_can_be_transferred(client, engine, monkeypatch):
    ids = _two(client, engine, monkeypatch)
    _overlay(client, engine, set_owner=True, owner="王小明", owner_pick=ids["E1"])
    _transfer(client, engine, ids["E2"])
    assert finding(engine).owner_emp == "E2"


def test_deleting_wrong_batch_restores_transfer_emp(client, engine, monkeypatch):
    ids = _two(client, engine, monkeypatch, dept2=B)
    _overlay(client, engine, set_owner=True, owner="王小明", owner_pick=ids["E1"])
    _transfer(client, engine, ids["E2"], dept=B)
    imp(client, [row(1, "第三人", "第三部")], "wrong.xlsx")
    items = client.get("/api/transfers/conflicts").json()
    items = items if isinstance(items, list) else items["items"]
    r = client.post("/api/transfers/conflicts/resolve", json={"item_ids": [items[0]["item_id"]], "choice": "excel"})
    assert r.status_code == 200 and r.json()["done"] == 1, r.text
    latest = client.get("/api/batches").json()[0]["id"]
    assert client.delete("/api/batches/%d" % latest).status_code == 200
    assert (finding(engine).owner_emp, _case_emp(engine)) == ("E2", "E2")


def test_case_backup_carries_emp(client, engine, monkeypatch):
    ids = _two(client, engine, monkeypatch)
    _overlay(client, engine, set_owner=True, owner="王小明", owner_pick=ids["E1"])
    with factory(engine)() as s:
        data = casebackup.export(s)
    _overlay(client, engine, set_owner=True, owner="王小明", owner_pick=ids["E2"])
    with factory(engine)() as s:
        assert casebackup.restore(s, data, apply=True, overwrite=True)["applied"]
    assert (finding(engine).owner_emp, _case_emp(engine)) == ("E1", "E1")


_OWNER_ATTRS = {"owner_override", "owner_emp", "owner_emp_for"}
# 動態欄名的 setattr 只准在這幾個函式（都不寫上面三個欄位，或刻意排除）
_DYNAMIC_SETATTR_OK = {("batchedit.py", "_restore_person"), ("casebackup.py", "restore"),
                       ("cases.py", "apply_owner_overrides"), ("directory.py", None), ("importcheck.py", None)}


def test_owner_identity_columns_are_written_only_in_identity():
    """以後有人在 identity.py 以外直接寫這三欄就會紅。"""
    bad = []
    for path in pathlib.Path(__file__).parents[1].joinpath("webvuln").rglob("*.py"):
        if path.name == "identity.py":
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        funcs = [n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Store) and node.attr in _OWNER_ATTRS:
                bad.append("%s:%d %s" % (path.name, node.lineno, node.attr))
            if isinstance(node, ast.keyword) and node.arg in _OWNER_ATTRS:
                bad.append("%s:%d %s=" % (path.name, node.value.lineno, node.arg))
            if isinstance(node, ast.Call) and getattr(node.func, "id", "") == "setattr":
                name = node.args[1]
                if isinstance(name, ast.Constant):
                    if name.value in _OWNER_ATTRS:
                        bad.append("%s:%d setattr" % (path.name, node.lineno))
                    continue
                inside = [f.name for f in funcs if f.lineno <= node.lineno <= f.end_lineno]
                if not any((path.name, f) in _DYNAMIC_SETATTR_OK for f in inside + [None]):
                    bad.append("%s:%d 動態 setattr" % (path.name, node.lineno))
    assert bad == []


# ── 二-2 ──
def _sole_ad_admin(engine, ad_enabled=True):
    with factory(engine)() as s:
        appsettings.set_ad_config(s, {"enabled": True})
        person(s, "E1", "甲一")
        s.commit()
        u = account(s, "E1", "super_admin", emp="E1", pw=None)
        roles.ensure_grants(s)
        s.commit()
        if not ad_enabled:
            appsettings.set_ad_config(s, {"enabled": False})
        return u.id


def test_sole_admin_marked_disabled_by_directory_is_not_suspended(engine):
    uid = _sole_ad_admin(engine)
    with factory(engine)() as s:
        e = s.execute(select(DirectoryEntry)).scalar_one()
        e.enabled = False
        s.commit()
        got = roles.check_changes(s)
        assert s.get(User, uid).role == "super_admin"
        assert got and got[0]["suspended"] is False


def test_sole_admin_is_protected_while_ad_is_switched_off(engine):
    uid = _sole_ad_admin(engine, ad_enabled=False)
    with factory(engine)() as s:
        assert roles.is_last_admin(s, s.get(User, uid)) is True


def test_env_ad_backend_counts_ad_admins(engine, monkeypatch):
    monkeypatch.setattr(config, "AUTH_BACKEND", "ad")
    with factory(engine)() as s:
        local = account(s, "boss", "super_admin")
        account(s, "E9", "super_admin", emp="E9", pw=None)
        assert roles.is_last_admin(s, local) is False


# ── 二-3 ──
def _as_u1_and_window(engine):
    with factory(engine)() as s:
        person(s, "E1", "王一")
        person(s, "E2", "李二", B)
        s.commit()
        account(s, "u1", name="王一", emp="E1")
        account(s, "win", "dept_admin", name="甲窗口")
        account(s, "boss", "super_admin")


@pytest.mark.parametrize("who", ["u1", "win"])
def test_gone_rows_can_still_be_exported(client, engine, monkeypatch, who):
    _as_u1_and_window(engine)
    imp(client, [row(1, "王一"), row(2, "王一")], "a.xlsx")
    old = finding(engine, "p1").id
    imp(client, [row(2, "王一")], "b.xlsx")
    monkeypatch.setattr(config, "NO_AUTH", False)
    login(client, who)
    r = client.post("/api/export/rows", json={"ids": [old]})
    assert r.status_code == (403 if who == "u1" else 200), r.text   # W80：一般使用者沒有比較畫面，舊批的列不給


def test_window_compare_keeps_opening_numbers(client, engine, monkeypatch):
    _as_u1_and_window(engine)
    imp(client, [row(1, "王一"), row(2, "王一")], "a.xlsx")
    imp(client, [row(1, "李二", B), row(2, "王一")], "b.xlsx")
    _overlay(client, engine, set_note=True, note="乙部機密備註")
    monkeypatch.setattr(config, "NO_AUTH", False)
    login(client, "win")
    prev = client.get("/api/compare/rows?side=prev&metric=unresolved").json()
    minus = client.get("/api/compare/rows?side=minus&metric=unresolved").json()
    assert (len(prev), len(minus)) == (2, 1)
    assert "乙部機密備註" not in str(prev + minus)


# ── 二-4 ──
def test_legacy_staff_keeps_weekly(engine):
    with factory(engine)() as s:
        u = account(s, "old", config.ROLE_STAFF)
        u.weekly_report = True
        s.commit()
        uid = u.id
    init_db(engine)
    with factory(engine)() as s:
        assert s.get(User, uid).weekly_report is True


def test_scheduled_inventory_mail_checks_role(engine):
    with factory(engine)() as s:
        for name, role in (("plain", "user"), ("win", "dept_admin")):
            u = account(s, name, role)
            u.email, u.weekly_report = name + "@x.tw", True
        s.commit()
        out, _rule, _notes = automail._inventory_recipients_ex(s, A, [])
    assert out == ["win@x.tw"]
