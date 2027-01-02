"""W30：「誰做的」欄位——最高管理員以外的回應只給姓名，不給帳號（AD 帳號就是員編）。
查不到姓名顯示「（未設姓名）」，不退回帳號。"""
import io

import openpyxl
import pytest
from sqlalchemy import select

from webvuln import actors, config, roles
from webvuln.main import app
from webvuln.models import AuditLog, BatchEdit, DirectoryEntry, User
from test_w23_review3 import A, account, factory, finding, imp, login, person, row

SUPER, WIN, NONAME, PLAIN, AUDIT, GONE = "80000001", "20001234", "30009999", "10007777", "40004444", "50005555"
ACCOUNTS = (SUPER, WIN, NONAME, PLAIN, AUDIT, GONE)
NAMELESS = "（未設姓名）"
PDF = b"%PDF-1.4 w30"


def _leaks(resp, viewer=None):
    """回應裡出現的帳號（員編）。viewer 自己的帳號不另外放行：清單上的欄位一樣要換成姓名。"""
    return sorted(a for a in ACCOUNTS if a in resp.text)


def _ok(r):
    assert r.status_code == 200, r.text
    return r


def _attach(client, fid, name):
    return _ok(client.post("/api/findings/%d/attachments?name=%s" % (fid, name), content=PDF + name.encode()))


def _bulk(client, ids, **kw):
    pre = _ok(client.post("/api/findings/bulk-overlay/preview", json=dict(ids=ids, set_progress=True, **kw))).json()
    return _ok(client.post("/api/findings/bulk-overlay",
                           json=dict(ids=ids, set_progress=True, expect=pre["expect"], **kw))).json()["batch_no"]


def _transfer(client, fid, pick):
    body = {"ids": [fid], "owner": "趙接手", "owner_pick": pick, "department": A, "reason": "業務移交"}
    pre = _ok(client.post("/api/transfers/preview", json=body)).json()
    return _ok(client.post("/api/transfers", json=dict(body, expect=pre["expect"]))).json()["transfer_no"]


TABLE = "IP\t弱點編號\t處理進度\n10.0.0.3\tp3\t處理中"


@pytest.fixture
def world(client, engine, monkeypatch):
    with factory(engine)() as s:
        es = {e: person(s, e, n, A) for e, n in ((WIN, "王窗口"), (PLAIN, "李承辦"), ("60006666", "趙接手"))}
        s.commit()
        pick = "d:%d" % es["60006666"].id
        account(s, SUPER, "super_admin", name="總管理")
        account(s, WIN, "dept_admin", name="王窗口", emp=WIN)
        account(s, NONAME, "dept_admin")                     # 顯示名＝帳號（沒設姓名）
        account(s, PLAIN, name="李承辦", emp=PLAIN)
        u = account(s, AUDIT, name="稽核員")
        roles.grant(s, SUPER, u, "company_ro", None, "A-1", "測試")
        s.commit()
    rows = [row(i, "李承辦") for i in (1, 2, 3, 4)]
    for i, r in enumerate(rows, 1):
        r["host"] = "10.0.0.%d" % i
    imp(client, rows)
    monkeypatch.setattr(config, "NO_AUTH", False)
    ids = {}

    login(client, WIN)
    ids.update({p: finding(engine, p).id for p in ("p1", "p2", "p3", "p4")})
    _attach(client, ids["p1"], "a.pdf")
    ids["batch"] = _bulk(client, [ids["p1"]], progress="處理中")
    _ok(client.post("/api/batch-edits/%d/undo" % ids["batch"]))
    ids["transfer"] = _transfer(client, ids["p2"], pick)
    ids["transfer_back"] = _transfer(client, ids["p4"], pick)
    _ok(client.post("/api/transfers/%d/undo" % ids["transfer_back"]))
    pv = _ok(client.post("/api/table-import/preview", json={"text": TABLE})).json()
    _ok(client.post("/api/table-import/apply", json={"text": TABLE, "expect": pv["expect"]}))
    fb = _ok(client.post("/api/feedback", json={"kind": "bug", "title": "標題"})).json()
    ids["fb"] = fb["id"]
    _ok(client.post("/api/feedback/%d/comments" % ids["fb"], json={"body": "留言"}))

    login(client, NONAME)
    _attach(client, ids["p1"], "b.pdf")
    ids["batch_noname"] = _bulk(client, [ids["p1"]], progress="要申請展延")
    _ok(client.post("/api/feedback/%d/vote" % ids["fb"], json={"vote": True}))
    _ok(client.post("/api/feedback/%d/comments" % ids["fb"], json={"body": "我也是"}))

    with factory(engine)() as s:   # 已經不存在的帳號、系統動作
        s.add(AuditLog(username=GONE, action="set_overlay", target="user:%s" % GONE, detail="x"))
        s.add(AuditLog(username="系統", action="set_overlay", target="x", detail="自動"))
        s.commit()

    login(client, SUPER)
    _ok(client.put("/api/feedback/%d" % ids["fb"], json={"reply": "收到"}))
    return ids


# ── 操作紀錄 ──
@pytest.mark.parametrize("viewer", [AUDIT, WIN, NONAME])   # 一般使用者沒有操作紀錄頁（W80）
def test_activity_shows_names_only(client, world, viewer):
    login(client, viewer)
    r = _ok(client.get("/api/my-activity?limit=2000"))
    assert _leaks(r) == [], r.text
    items = r.json()["items"]
    assert items
    if viewer == AUDIT:
        who = {i["username"] for i in items}
        assert {"王窗口", "總管理", NAMELESS, "系統"} <= who, who


def test_activity_super_still_sees_accounts(client, world):
    login(client, SUPER)
    who = {i["username"] for i in _ok(client.get("/api/my-activity?limit=2000")).json()["items"]}
    assert {SUPER, WIN, NONAME, GONE, "系統"} <= who, who


# ── 歷程文字 ──
@pytest.mark.parametrize("viewer", [AUDIT, WIN, PLAIN])
def test_history_text_has_names_only(client, engine, world, viewer):
    login(client, viewer)
    r = _ok(client.get("/api/findings/%d/history" % world["p1"]))
    assert _leaks(r) == [], r.text
    texts = [i["text"] for i in r.json()["items"]]
    assert any(t.startswith("王窗口：") for t in texts), texts
    assert any(t.startswith(NAMELESS + "：") for t in texts), texts


def test_history_super_still_sees_accounts(client, world):
    login(client, SUPER)
    texts = [i["text"] for i in _ok(client.get("/api/findings/%d/history" % world["p1"])).json()["items"]]
    assert any(t.startswith(WIN + "：") for t in texts) and any(t.startswith(NONAME + "：") for t in texts), texts


def test_history_stored_text_is_not_rewritten(client, engine, world):
    login(client, AUDIT)
    _ok(client.get("/api/findings/%d/history" % world["p1"]))
    with factory(engine)() as s:
        assert s.execute(select(AuditLog.id).where(AuditLog.username == WIN)).first()
        assert s.execute(select(BatchEdit.id).where(BatchEdit.username == WIN)).first()


# ── 附件上傳者 ──
@pytest.mark.parametrize("viewer", [AUDIT, WIN, PLAIN])
def test_attachment_uploader_is_name(client, world, viewer):
    login(client, viewer)
    r = _ok(client.get("/api/findings/%d/attachments" % world["p1"]))
    assert _leaks(r) == [], r.text
    assert {a["uploaded_by"] for a in r.json()} == {"王窗口", NAMELESS}


def test_attachment_upload_response_is_name(client, world):
    login(client, WIN)
    assert _attach(client, world["p3"], "c.pdf").json()["uploaded_by"] == "王窗口"
    login(client, SUPER)
    who = {a["uploaded_by"] for a in _ok(client.get("/api/findings/%d/attachments" % world["p1"])).json()}
    assert who == {WIN, NONAME}


# ── 批次紀錄 ──
@pytest.mark.parametrize("viewer,key,name", [(WIN, "batch", "王窗口"), (NONAME, "batch_noname", NAMELESS)])
def test_batch_operator_and_reverter_are_names(client, world, viewer, key, name):
    login(client, viewer)
    lst = _ok(client.get("/api/batch-edits"))
    d = _ok(client.get("/api/batch-edits/%d" % world[key]))
    assert _leaks(lst) == [] and _leaks(d) == [], (lst.text, d.text)
    assert d.json()["username"] == name
    if key == "batch":
        assert d.json()["reverted_by"] == "王窗口"
        assert {b["reverted_by"] for b in lst.json()["items"]} >= {"王窗口"}


def test_batch_super_still_sees_accounts(client, world):
    login(client, SUPER)
    d = _ok(client.get("/api/batch-edits/%d" % world["batch"])).json()
    assert d["username"] == WIN and d["reverted_by"] == WIN


# ── 轉單經手人 ──
@pytest.mark.parametrize("viewer", [AUDIT, WIN])
def test_transfer_handler_is_name(client, world, viewer):
    login(client, viewer)
    lst = _ok(client.get("/api/transfers"))
    d = _ok(client.get("/api/transfers/%d" % world["transfer_back"]))
    assert _leaks(lst) == [] and _leaks(d) == [], (lst.text, d.text)
    assert d.json()["by"] == "王窗口" and d.json()["reverted_by"] == "王窗口"


def test_transfer_by_nameless_account_does_not_fall_back(client, engine, world):
    with factory(engine)() as s:   # 轉單當下沒姓名：存的 by_name 就是帳號
        from webvuln.models import Transfer
        t = s.get(Transfer, world["transfer"])
        t.username = t.by_name = NONAME
        s.commit()
    login(client, AUDIT)
    r = _ok(client.get("/api/transfers/%d" % world["transfer"]))
    assert r.json()["by"] == NAMELESS and _leaks(r) == [], r.text
    login(client, SUPER)
    assert _ok(client.get("/api/transfers/%d" % world["transfer"])).json()["by"] == NONAME


# ── 貼上申請表：上次匯入／修改是誰 ──
def test_table_preview_previous_actor_is_name(client, world):
    login(client, WIN)
    r = _ok(client.post("/api/table-import/preview", json={"text": TABLE}))
    assert _leaks(r) == [], r.text
    j = r.json()
    assert [s["by"] for s in j["seen_before"]] == ["王窗口"]
    assert [i["last_by"] for g in j["groups"] for i in g["items"]] == ["王窗口"]
    login(client, SUPER)
    j = _ok(client.post("/api/table-import/preview", json={"text": TABLE})).json()
    assert [s["by"] for s in j["seen_before"]] == [WIN]


# ── 意見回饋 ──
@pytest.mark.parametrize("viewer", [AUDIT, WIN, NONAME, PLAIN])
def test_feedback_people_are_names(client, world, viewer):
    login(client, viewer)
    lst = _ok(client.get("/api/feedback"))
    d = _ok(client.get("/api/feedback/%d" % world["fb"]))
    v = _ok(client.get("/api/feedback/%d/votes" % world["fb"]))
    assert [a for a in _leaks(d) + _leaks(v) if a in ACCOUNTS] == [], (d.text, v.text)
    j = lst.json()
    assert j["me"] == viewer                                     # 自己的身分照給
    assert [a for a in ACCOUNTS if a in str(j["items"])] == [], j
    assert j["items"][0]["mine"] is (viewer == WIN)
    det = d.json()
    assert det["reporter"] == det["reporter_name"] == "王窗口"
    assert [c["author"] for c in det["comment_list"]][:2] == ["王窗口", NAMELESS]
    assert {h["actor"] for h in det["history"]} >= {"王窗口", "總管理"}
    assert [x["name"] for x in v.json()["items"]] == ["王窗口", NAMELESS]


def test_feedback_super_still_sees_accounts(client, world):
    login(client, SUPER)
    d = _ok(client.get("/api/feedback/%d" % world["fb"])).json()
    assert d["reporter"] == WIN
    assert {h["actor"] for h in d["history"]} >= {WIN, SUPER}


# ── 姓名裡夾帶帳號／員編 ──
@pytest.mark.parametrize("username,display,emp,expect", [
    ("20001234", "王窗口", "20001234", "王窗口"),
    ("20001234", "20001234", None, NAMELESS),
    ("20001234", "王窗口(20001234)", None, NAMELESS),
    ("20001234@corp.example", "20001234", None, NAMELESS),
    ("CORP\\20001234", "王窗口 20001234", None, NAMELESS),
    ("wang.xm", "王窗口 20001234", "20001234", NAMELESS),
    ("wang.xm", "WANG.XM", None, NAMELESS),
    ("boss", "", None, NAMELESS),
    ("boss", None, None, NAMELESS),
    ("amy", "Amy Chen", None, "Amy Chen"),
    ("amy", "AMY", None, "AMY"),
    ("amy", "amy", None, NAMELESS),
    ("chen@corp.example", "chen", None, NAMELESS),
])
def test_display_name_never_carries_the_account(session, username, display, emp, expect):
    session.add(User(username=username, display_name=display, employee_id=emp, role="user", is_active=True))
    session.commit()
    n = actors.namer(session, full=False)
    assert n.name(username) == expect
    assert n.name(username.upper()) == expect
    assert n.stored(username, username) == expect
    assert actors.namer(session, full=True).name(username) == username


def test_system_actors_and_blank_are_kept(session):
    n = actors.namer(session, full=False)
    for a in ("系統", "(系統)", "(未登入)", "(每週排程)", "系統（既有帳號補登）", "", None):
        assert n.name(a) == a
    assert n.name("99999999") == NAMELESS


# ── 盤點有沒有漏：讀取端點全掃＋Excel 匯出 ──
@pytest.mark.parametrize("viewer", [AUDIT, WIN, NONAME, PLAIN])
def test_no_read_endpoint_or_export_carries_accounts(client, engine, world, viewer):
    login(client, viewer)
    fids = [world[p] for p in ("p1", "p2", "p3", "p4")]
    subs = {"finding_id": fids, "batch_no": [world["batch"], world["batch_noname"]],
            "transfer_no": [world["transfer"], world["transfer_back"]], "item_id": [world["fb"]],
            "att_id": [], "position": [], "gid": []}
    urls = []
    for route in app.routes:
        path = getattr(route, "path", "")
        if "GET" not in (getattr(route, "methods", None) or ()) or not path.startswith("/api/"):
            continue
        if path == "/api/me":   # 自己的身分
            continue
        if "{" not in path:
            urls.append(path)
            continue
        key = path.split("{")[1].split("}")[0]
        urls += [path.replace("{%s}" % key, str(v)) for v in subs.get(key, []) if path.count("{") == 1]
    bad, seen = {}, 0
    for url in urls:
        r = client.get(url)
        if r.status_code != 200:
            continue
        seen += 1
        text = r.text
        if "spreadsheetml" in r.headers.get("content-type", ""):
            text = _xlsx_text(r.content)
        if url == "/api/feedback":
            text = str(r.json()["items"])
        hit = sorted(a for a in ACCOUNTS if a in text)
        if url == "/api/snapshot-meta":   # 快取鑑別碼含看的人自己的帳號（不是「誰做的」）
            hit = [a for a in hit if a != viewer]
        if hit:
            bad[url] = hit
    assert seen > 15 and bad == {}, (seen, bad)
    r = client.post("/api/export/rows", json={"ids": [world["p1"]]})
    if r.status_code == 200:
        assert [a for a in ACCOUNTS if a in _xlsx_text(r.content)] == []


def _xlsx_text(data: bytes) -> str:
    wb = openpyxl.load_workbook(io.BytesIO(data), read_only=True)
    return "\n".join(str(c) for ws in wb.worksheets for row_ in ws.iter_rows(values_only=True) for c in row_
                     if c is not None)
