"""W80：純一般使用者（只有 R5）登入後只看得到自己的弱點。
被拿掉的功能（總覽、週報、查核、貼表、查同部門落點、其他功能裡的紀錄）後端一律 403；其他角色行為不變。"""
import json
import shutil
import subprocess
from pathlib import Path

import pytest
from sqlalchemy.orm import Session, sessionmaker

from webvuln import config, security
from webvuln.models import RoleGrant, User

A, B = "資訊架構部", "網路部"
WEBEXT = Path(__file__).resolve().parents[1] / "frontend" / "js" / "webext.js"

# 純一般使用者要擋的接口
GET_BLOCKED = (
    "/api/summary", "/api/owner-summary", "/api/ranking", "/api/sla", "/api/matrix", "/api/stage-stats", "/api/sheets",
    "/api/report", "/api/close-stats", "/api/trend",
    "/api/reconcile", "/api/compare", "/api/compare/rows", "/api/batches", "/api/cases",
    "/api/dept-query?q=h2", "/api/directory/search?q=李二", "/api/directory/departments",
    "/api/transfers", "/api/transfers/conflicts", "/api/transfers/1",
    "/api/my-activity",
)
POST_BLOCKED = ("/api/table-import/preview", "/api/table-import/apply", "/api/transfers/1/undo")


def _row(h, owner, dept, port=None):
    raw = {"Host": h}
    if port:
        raw["Port"] = port
    return dict(sheet_key="1-s", plugin_id="p" + h, name="弱點" + h, host=h, severity="High", owner=owner,
                department=dept, remediation_due="2026-07-19", close_status="未結案", raw=raw)


def _import(client, rows, name="t.xlsx"):
    assert client.post("/api/import", json={"source_file": name, "findings": rows}).status_code == 200


def _users(engine):
    with sessionmaker(bind=engine, expire_on_commit=False, class_=Session)() as s:
        mk = lambda u, role, name: security.create_user(s, u, "pw12345", role=role, display_name=name, department=A)
        mk("boss", "super_admin", "管理員")
        ro, mgr = mk("ro", "user", "稽核"), mk("mgr", "user", "主管")
        mk("win", "dept_admin", "窗口")
        mk("one", "user", "王一")
        mk("none", "user", "沒有人")
        s.add(RoleGrant(user_id=ro.id, role="company_ro", status="active"))
        s.add(RoleGrant(user_id=mgr.id, role="manager", departments=[A], status="active"))
        s.commit()


def _login(client, who):
    client.cookies.clear()
    assert client.post("/api/login", json={"username": who, "password": "pw12345"}).status_code == 200


@pytest.fixture
def ready(client, engine, monkeypatch):
    _import(client, [_row("h1", "王一", A, 443), _row("h2", "李二", A), _row("h3", "張三", B)])
    ids = {f["host"].split(":")[0]: f["id"] for f in client.get("/api/findings").json()}
    _users(engine)
    monkeypatch.setattr(config, "NO_AUTH", False)
    return ids


@pytest.mark.parametrize("who,expect", [("one", True), ("none", True), ("boss", False), ("ro", False),
                                        ("mgr", False), ("win", False)])
def test_me_flags_personal_only(client, ready, who, expect):
    _login(client, who)
    assert client.get("/api/me").json()["personal_only"] is expect


def test_open_mode_is_not_personal(client):
    assert not client.get("/api/me").json().get("personal_only")


@pytest.mark.parametrize("url", GET_BLOCKED)
def test_personal_get_blocked(client, ready, url):
    _login(client, "one")
    assert client.get(url).status_code == 403


@pytest.mark.parametrize("url", POST_BLOCKED)
def test_personal_post_blocked(client, ready, url):
    _login(client, "one")
    assert client.post(url, json={"text": "IP\t處理進度\n10.0.0.1\t處理中"}).status_code == 403


@pytest.mark.parametrize("who", ["boss", "ro", "mgr", "win"])
def test_other_roles_not_blocked(client, ready, who):
    _login(client, who)
    for url in GET_BLOCKED:
        if url.startswith("/api/transfers/1"):
            continue   # 編號不存在／不是自己的：本來就 403／404
        assert client.get(url).status_code == 200, url


@pytest.mark.parametrize("grant", ["company_ro", "manager"])
def test_r5_plus_grant_is_not_personal(client, engine, ready, grant):
    with sessionmaker(bind=engine, expire_on_commit=False, class_=Session)() as s:
        uid = s.query(User).filter_by(username="one").one().id
        s.add(RoleGrant(user_id=uid, role=grant, departments=[A], status="active"))
        s.commit()
    _login(client, "one")
    assert client.get("/api/me").json()["personal_only"] is False
    assert client.get("/api/report").status_code == 200


def test_personal_sees_only_own(client, ready):
    _login(client, "one")
    assert [r["host"] for r in client.get("/api/findings").json()] == ["h1:443"]
    assert client.get("/api/departments").json() == [A]
    assert client.get("/api/owners").json() == ["王一"]
    assert client.get("/api/snapshot-meta").json()["row_count"] == 1   # 不給全公司筆數
    for url in ("/api/findings?status=全部", "/api/findings?department=網路部", "/api/findings?owner=李二&status=全部",
                "/api/snapshot", "/api/snapshot?full=1", "/api/departments", "/api/owners"):
        text = client.get(url).text
        for other in ("h2", "h3", "李二", "張三", B):
            assert other not in text, (url, other)
    for other in ("h2", "h3"):
        for tail in ("history", "raw", "attachments"):
            assert client.get("/api/findings/%d/%s" % (ready[other], tail)).status_code == 403
        assert client.post("/api/findings/%d/overlay" % ready[other],
                           json={"set_note": True, "note": "x"}).status_code == 403
        p = client.post("/api/findings/bulk-overlay/preview",
                        json={"ids": [ready[other]], "set_note": True, "note": "x"})
        assert p.json()["items"] == [] and other not in p.text
    assert client.get("/api/export").status_code == 403
    assert client.post("/api/export/rows", json={"ids": [ready["h1"], ready["h2"]]}).status_code == 403


def test_personal_zero_rows(client, ready):
    _login(client, "none")
    assert client.get("/api/findings").json() == []
    assert client.get("/api/departments").json() == []
    assert client.get("/api/snapshot-meta").json()["row_count"] == 0


def test_personal_cannot_export_old_batch_rows(client, ready, monkeypatch):
    """上一批原本是自己的、這批改給別人：一般使用者不能再拿舊列匯出。"""
    monkeypatch.setattr(config, "NO_AUTH", True)
    client.cookies.clear()
    _import(client, [_row("h1", "李二", A, 443), _row("h2", "李二", A), _row("h3", "張三", B)], "u.xlsx")
    monkeypatch.setattr(config, "NO_AUTH", False)
    _login(client, "one")
    assert client.post("/api/export/rows", json={"ids": [ready["h1"]]}).status_code == 403


def test_own_write_still_works(client, ready):
    _login(client, "one")
    r = client.post("/api/findings/%d/overlay" % ready["h1"], json={"set_progress": True, "progress": "處理中"})
    assert r.status_code == 200
    assert client.get("/api/findings").json()[0]["progress"] == "處理中"


def test_demoted_window_undo_hides_rows_no_longer_readable(client, engine, ready):
    """窗口時改過別人的列，降成一般使用者後復原：回應不得帶別人的主機與弱點名稱。"""
    _login(client, "win")
    r = client.post("/api/findings/bulk-overlay",
                    json={"ids": [ready["h2"]], "set_note": True, "note": "窗口備註"})
    no = r.json()["batch_no"]
    with sessionmaker(bind=engine, expire_on_commit=False, class_=Session)() as s:
        s.query(User).filter_by(username="win").one().role = "user"
        s.commit()
    _login(client, "win")
    r = client.get("/api/batch-edits/%d" % no)
    assert r.status_code == 200 and "h2" not in r.text and "李二" not in r.text, r.text
    r = client.post("/api/batch-edits/%d/undo" % no)
    assert r.status_code == 200, r.text
    assert "h2" not in r.text


# ── 前端：排序與「現在要做什麼」（拿 webext.js 裡那一段用 node 跑） ──
@pytest.mark.skipif(not shutil.which("node"), reason="沒有 node")
def test_mine_sort_and_action():
    block = WEBEXT.read_text(encoding="utf-8").split("// <wxMine>", 1)[1].split("// </wxMine>", 1)[0]
    rows = [
        {"k": "later", "overdue_days": None, "effective_due": "2099-03-01"},
        {"k": "nodue", "overdue_days": None, "effective_due": None},
        {"k": "late3", "overdue_days": 3, "effective_due": "2026-01-01"},
        {"k": "soon", "overdue_days": 0, "effective_due": "2099-01-01"},
        {"k": "late90", "overdue_days": 90, "effective_due": "2025-10-01"},
    ]
    cases = [
        {"progress": "", "overdue_days": 5, "stage": "原始修補期限"},
        {"progress": "", "overdue_days": 5, "stage": "首次展延中"},
        {"progress": "", "should_apply": True, "stage": "原始修補期限"},
        {"progress": "處理中"},
        {"progress": "等複掃", "overdue_days": 5},
        {"progress": "展延送審中"},
        {"progress": "要申請例外"},
        {"progress": "", "apply_bucket": "app"},
        {"progress": ""},
    ]
    keys = ["展延", "例外", "展延", "結案申請中", "複掃", "核准", "例外", "核准", "修補"]
    js = block + ("\nconst rows=%s, cases=%s;\n"
                  "console.log(JSON.stringify([mineSort(rows).map(r=>r.k), cases.map(mineAction)]));"
                  % (json.dumps(rows), json.dumps(cases)))
    out = subprocess.run(["node", "-e", js], capture_output=True, encoding="utf-8", check=True).stdout
    order, acts = json.loads(out)
    assert order == ["late90", "late3", "soon", "later", "nodue"]
    for text, key in zip(acts, keys):
        assert key in text, (text, key)
