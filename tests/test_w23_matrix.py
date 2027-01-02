"""W23 權限矩陣：5 種角色（＋未登入）× 每一個 /api 入口。
「可」＝沒有被 401／403 擋（可能因為測試用的假參數回 400／404／422）；「擋」＝403；未登入＝401。
新增端點沒列進 ENTRIES，test_every_endpoint_listed 會紅。"""
import pytest
from fastapi.routing import APIRoute
from sqlalchemy.orm import Session, sessionmaker

from webvuln import attachments, config, security
from webvuln import main as m
from webvuln.models import RoleGrant

A, B = "資訊架構部", "網路部"
ALL = ("r1", "r2", "r3", "r4", "r5")
R1 = ("r1",)
DEPT_READ = ("r1", "r2", "r3", "r4")       # 看得到整個甲部
ALL_READ = ("r1", "r2")                    # 看得到全公司
WRITE_OWN = ("r1", "r4", "r5")
WRITE_DEPT = ("r1", "r4")
NOT_R5 = ("r1", "r2", "r3", "r4")         # W80：純一般使用者拿掉的功能
WRITE_NOT_R5 = ("r1", "r4")

# (方法, 路由樣板, 實際網址, 內容, 可用角色)。{own}＝甲部、r5 名下；{peer}＝甲部、別人名下；{other}＝乙部
ENTRIES = []


def E(method, route, allow, url=None, body=None):
    ENTRIES.append((method, route, url or route, body, allow))


for r in ("/api/departments", "/api/owners", "/api/findings", "/api/snapshot", "/api/snapshot-meta", "/api/me",
          "/api/directory/status", "/api/batch-edits"):
    E("GET", r, ALL)
for r in ("/api/sheets", "/api/reconcile", "/api/owner-summary", "/api/summary", "/api/ranking", "/api/sla",
          "/api/close-stats", "/api/trend", "/api/batches", "/api/compare", "/api/compare/rows", "/api/matrix",
          "/api/stage-stats", "/api/report", "/api/cases", "/api/transfers",
          "/api/transfers/conflicts", "/api/my-activity", "/api/directory/departments"):
    E("GET", r, NOT_R5)
E("GET", "/api/dept-query", NOT_R5, "/api/dept-query?q=h1")
E("GET", "/api/directory/search", NOT_R5, "/api/directory/search?q=王一")
E("GET", "/api/health", ALL)

# 寄送輪查詢（P18）：能寄信的角色才看得到；週報狀態限弱點管理員
E("GET", "/api/send-weekly/status", R1)
E("GET", "/api/mail-runs", WRITE_DEPT)
E("GET", "/api/mail-runs/by-request/{request_id}", WRITE_DEPT, "/api/mail-runs/by-request/x")
E("GET", "/api/mail-runs/{run_id}", WRITE_DEPT, "/api/mail-runs/999")

# 讀單筆：歷程與附件
for tpl, pre in (("/api/findings/{finding_id}/history", "history"), ("/api/findings/{finding_id}/attachments", "attachments")):
    E("GET", tpl, ALL, "/api/findings/{own}/%s" % pre)
    E("GET", tpl, DEPT_READ, "/api/findings/{peer}/%s" % pre)
    E("GET", tpl, ALL_READ, "/api/findings/{other}/%s" % pre)
E("GET", "/api/attachments/{att_id}/download", ALL, "/api/attachments/{att_own}/download")
E("GET", "/api/attachments/{att_id}/download", DEPT_READ, "/api/attachments/{att_peer}/download")
E("GET", "/api/attachments/{att_id}/download", ALL_READ, "/api/attachments/{att_other}/download")

# 原始資料（W21）：可讀範圍同歷程
E("GET", "/api/findings/{finding_id}/raw", ALL, "/api/findings/{own}/raw")
E("GET", "/api/findings/{finding_id}/raw", DEPT_READ, "/api/findings/{peer}/raw")
E("GET", "/api/findings/{finding_id}/raw", ALL_READ, "/api/findings/{other}/raw")

# 貼上申請表（W25）：唯讀角色擋；能改哪些列由內容逐筆判斷（test_w23_merge）
sheet = {"text": "IP\t處理進度\n10.0.0.1\t處理中"}
E("POST", "/api/table-import/preview", WRITE_NOT_R5, body=sheet)
E("POST", "/api/table-import/apply", WRITE_NOT_R5, body=sheet)

# 回報與許願池（W22）：登入就能用；處理與設定限弱點管理員
E("GET", "/api/feedback", ALL)
E("POST", "/api/feedback", ALL, body={"kind": "bug", "title": "t", "body": "內容"})
E("GET", "/api/feedback/{item_id}", ALL, "/api/feedback/999")
E("GET", "/api/feedback/{item_id}/votes", ALL, "/api/feedback/999/votes")
E("POST", "/api/feedback/{item_id}/images", ALL, "/api/feedback/999/images?name=a.png", b"x")
E("GET", "/api/feedback/{item_id}/images/{position}", ALL, "/api/feedback/999/images/1")
E("POST", "/api/feedback/{item_id}/comments", ALL, "/api/feedback/999/comments", {"body": "x"})
E("POST", "/api/feedback/{item_id}/vote", ALL, "/api/feedback/999/vote", {"vote": True})
E("POST", "/api/feedback/{item_id}/confidential", ALL, "/api/feedback/999/confidential")
E("PUT", "/api/feedback/{item_id}", R1, "/api/feedback/999", {"status": "doing"})
E("POST", "/api/feedback-settings", R1, body={})

# 匯出
E("GET", "/api/export", DEPT_READ)
E("POST", "/api/export/log", ALL, body={"kind": "csv", "condition": "x", "count": 1})
E("POST", "/api/export/rows", ALL, body={"ids": ["{own}"]})
E("POST", "/api/export/rows", DEPT_READ, body={"ids": ["{own}", "{peer}"]})
E("POST", "/api/export/rows", ALL_READ, body={"ids": ["{own}", "{other}"]})

# 寫入
note = {"set_note": True, "note": "x"}
E("POST", "/api/findings/{finding_id}/overlay", WRITE_OWN, "/api/findings/{own}/overlay", note)
E("POST", "/api/findings/{finding_id}/overlay", WRITE_DEPT, "/api/findings/{peer}/overlay", note)
E("POST", "/api/findings/{finding_id}/overlay", R1, "/api/findings/{other}/overlay", note)
E("POST", "/api/findings/bulk-overlay/preview", WRITE_OWN, body=dict(note, ids=["{own}"]))
E("POST", "/api/findings/bulk-overlay", WRITE_OWN, body=dict(note, ids=["{own}"]))
E("POST", "/api/findings/{finding_id}/attachments", WRITE_OWN, "/api/findings/{own}/attachments?name=z.pdf", b"z")
E("POST", "/api/findings/{finding_id}/attachments", WRITE_DEPT, "/api/findings/{peer}/attachments?name=z.pdf", b"z")
E("POST", "/api/findings/{finding_id}/attachments", R1, "/api/findings/{other}/attachments?name=z.pdf", b"z")
E("POST", "/api/attachments/bulk", WRITE_OWN, "/api/attachments/bulk?name=y.pdf&ids={own}", b"y")
E("DELETE", "/api/attachments/{att_id}", R1, "/api/attachments/{att_other}")
E("DELETE", "/api/attachments/{att_id}", WRITE_DEPT, "/api/attachments/{att_peer}")
E("DELETE", "/api/attachments/{att_id}", WRITE_OWN, "/api/attachments/{att_own}")
E("GET", "/api/batch-edits/{batch_no}", ALL, "/api/batch-edits/999")
E("POST", "/api/batch-edits/{batch_no}/undo", WRITE_OWN, "/api/batch-edits/999/undo")

# 轉單
tr = {"ids": ["{own}"], "owner": "李二", "department": A, "reason": "測", "expect": {}}
E("POST", "/api/transfers/preview", WRITE_DEPT, body=tr)
E("POST", "/api/transfers", WRITE_DEPT, body=tr)
E("GET", "/api/transfers/{transfer_no}", NOT_R5, "/api/transfers/999")
E("POST", "/api/transfers/{transfer_no}/undo", WRITE_NOT_R5, "/api/transfers/999/undo")
E("POST", "/api/transfers/conflicts/resolve", WRITE_DEPT, body={"item_ids": [999], "choice": "excel"})

# 寄信
E("GET", "/api/send-reminders/preview", WRITE_DEPT)
E("GET", "/api/send-reminders/sample", WRITE_DEPT)
E("POST", "/api/send-reminders", WRITE_DEPT, body={})
E("POST", "/api/my-weekly", WRITE_DEPT, body={"enabled": True})

# 只有弱點管理員
E("POST", "/api/import", R1, body={"findings": "壞格式"})
E("GET", "/api/import-report", R1)
E("GET", "/api/recompute/source", R1)
E("POST", "/api/recompute", R1, body={"batch_id": 999, "rules_version": "x", "items": []})
E("DELETE", "/api/batches/{batch_id}", R1, "/api/batches/999")
E("GET", "/api/cases/backup", R1)
E("POST", "/api/cases/restore", R1, body={"data": {}})
E("POST", "/api/cases/purge-orphans", R1)
for r in ("/api/ad-settings", "/api/users", "/api/email-settings", "/api/mail-log", "/api/general-settings",
          "/api/users/ad-import/last", "/api/directory", "/api/auto-mail", "/api/auto-mail/alerts"):
    E("GET", r, R1)
E("POST", "/api/ad-settings", R1, body={})
E("POST", "/api/ad-test", R1, body={"login": "x", "password": ""})
E("POST", "/api/users/{user_id}/role", R1, "/api/users/999/role", {})
E("POST", "/api/users/{user_id}/dept-lock", R1, "/api/users/999/dept-lock")
E("POST", "/api/email-settings", R1, body={})
E("POST", "/api/email-test", R1, body={})
E("POST", "/api/general-settings", R1, body={})
E("POST", "/api/users/fetch-ad-mails", R1, body={"login": "x", "password": ""})
E("POST", "/api/users/ad-import", R1, body={})
E("POST", "/api/users/ad-import/confirm", R1, body={"name": "x", "employee_id": "y"})
E("POST", "/api/directory/groups", R1, body={"name": "", "email": ""})
E("POST", "/api/directory/persons", R1, body={"name": "", "employee_id": "", "department": "", "email": ""})
E("DELETE", "/api/directory/groups/{gid}", R1, "/api/directory/groups/999")
E("POST", "/api/send-weekly", R1)
E("PUT", "/api/auto-mail", R1, body={"departments": "壞格式"})
E("POST", "/api/auto-mail/escalate", R1, body={"enabled": False})
E("POST", "/api/auto-mail/preview", R1, body={})
E("POST", "/api/auto-mail/test", R1, body={})
E("POST", "/api/auto-mail/test-run", R1, body={})
E("POST", "/api/auto-mail/run-now", R1, body={})
E("POST", "/api/auto-mail/pause-week", R1, body={"week": ""})
E("POST", "/api/users/local", R1, body={"username": "", "password": ""})
E("POST", "/api/users/seed-test", R1, body={"password": ""})
E("DELETE", "/api/users/{user_id}", R1, "/api/users/999")

E("GET", "/api/roles", R1)
E("GET", "/api/roles/export", R1)
E("GET", "/api/roles/unresolved", R1)
E("POST", "/api/roles/unresolved/assign", R1, body={"finding_id": 999999, "employee_id": "X"})
E("POST", "/api/roles/grant", R1, body={"user_id": 999, "role": "manager"})
E("POST", "/api/roles/revoke", R1, body={"user_id": 999, "role": "manager"})
E("POST", "/api/roles/reconfirm", R1, body={"grant_id": 999})

NO_MATRIX = {("POST", "/api/login"), ("POST", "/api/logout")}   # 本身就是登入登出


def seed(client, engine):
    def row(h, owner, dept):
        return dict(sheet_key="1-s", plugin_id="p" + h, name="弱點" + h, host=h, severity="High", owner=owner,
                    department=dept, remediation_due="2026-07-19", close_status="未結案", raw={"Host": h})
    assert client.post("/api/import", json={"source_file": "t.xlsx", "findings": [
        row("h1", "王一", A), row("h2", "李二", A), row("h3", "張三", B)]}).status_code == 200
    ids = {f["host"]: f["id"] for f in client.get("/api/findings").json()}
    ctx = {"own": ids["h1"], "peer": ids["h2"], "other": ids["h3"]}
    for k in ("own", "peer", "other"):
        r = client.post("/api/findings/%d/attachments?name=%s.pdf" % (ctx[k], k), content=b"data")
        ctx["att_" + k] = r.json()["id"]
    with sessionmaker(bind=engine, expire_on_commit=False, class_=Session)() as s:
        mk = lambda u, role, name: security.create_user(s, u, "pw12345", role=role, display_name=name, department=A)
        mk("r1", "super_admin", "管理員")
        ro, mgr = mk("r2", "user", "稽核"), mk("r3", "user", "主管")
        mk("r4", "dept_admin", "窗口")
        mk("r5", "user", "王一")
        s.add(RoleGrant(user_id=ro.id, role="company_ro", status="active"))
        s.add(RoleGrant(user_id=mgr.id, role="manager", departments=[A], status="active"))
        s.commit()
    return ctx


def fill(v, ctx):
    if isinstance(v, str):
        if v.startswith("{") and v.endswith("}") and v[1:-1] in ctx:
            return ctx[v[1:-1]]
        return v.format(**ctx) if "{" in v else v
    if isinstance(v, list):
        return [fill(x, ctx) for x in v]
    if isinstance(v, dict):
        return {k: fill(x, ctx) for k, x in v.items()}
    return v


def call(client, method, url, body, ctx):
    url = url.format(**ctx)
    if isinstance(body, bytes):
        return client.request(method, url, content=body)
    return client.request(method, url, json=None if body is None else fill(body, ctx))


@pytest.fixture
def uploads(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "UPLOAD_DIR", tmp_path / "up")


@pytest.mark.parametrize("who", ALL + ("anon",))
def test_matrix(client, engine, monkeypatch, uploads, who):
    ctx = seed(client, engine)
    monkeypatch.setattr(config, "NO_AUTH", False)
    client.cookies.clear()
    if who != "anon":
        assert client.post("/api/login", json={"username": who, "password": "pw12345"}).status_code == 200
    wrong = []
    for method, _route, url, body, allow in ENTRIES:
        code = call(client, method, url, body, ctx).status_code
        if who == "anon":
            ok = code == 200 if _route in ("/api/health", "/api/me") else code == 401
        else:
            ok = (code not in (401, 403, 500)) if who in allow else code == 403
        if not ok:
            wrong.append("%s %s → %s（%s）" % (method, url, code, "應可" if who in allow else "應擋"))
    assert wrong == [], "\n".join(wrong)


def test_every_endpoint_listed():
    real = {(meth, r.path) for r in m.app.routes if isinstance(r, APIRoute) for meth in r.methods
            if r.path.startswith("/api/")}
    listed = {(e[0], e[1]) for e in ENTRIES} | NO_MATRIX
    assert real - listed == set()
    assert listed - real == set()
