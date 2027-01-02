"""W29：開登入時，沒登入就看不到任何資料（清單、統計、Excel 下載）。免登入／FORCE_OPEN 行為不變。"""
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest
from fastapi.routing import APIRoute
from sqlalchemy.orm import Session, sessionmaker

from webvuln import appsettings, config, security
from webvuln import main as m
from webvuln.models import AppSetting

# 登入前必須能呼叫的只有這四支；要加新的必須改這裡並說明理由
PUBLIC = {"/api/health", "/api/login", "/api/logout", "/api/me"}

READS = ["/api/snapshot", "/api/snapshot?full=1", "/api/snapshot-meta", "/api/export", "/api/cases",
         "/api/findings", "/api/summary", "/api/report", "/api/owners", "/api/owner-summary",
         "/api/departments", "/api/sheets", "/api/ranking", "/api/sla", "/api/close-stats", "/api/trend",
         "/api/batches", "/api/compare", "/api/compare/rows", "/api/matrix", "/api/stage-stats",
         "/api/reconcile"]


@pytest.fixture(autouse=True)
def _fresh_open_cache(monkeypatch):
    """_open_mode 記住上一次讀到的值；每支測試從「從沒讀到過」開始。"""
    monkeypatch.setattr(m, "_last_open", None, raising=False)


def _seed(client, engine):
    with sessionmaker(bind=engine, expire_on_commit=False, class_=Session)() as s:
        security.create_user(s, "boss", "pw12345", role=config.ROLE_SUPER)
        security.create_user(s, "wang", "pw12345", role=config.ROLE_USER, display_name="王五",
                             department="資訊架構部")
        security.create_user(s, "lead", "pw12345", role=config.ROLE_DEPT_ADMIN, department="資訊架構部")
    rows = [{"host": h, "plugin_id": "p-" + h, "name": "n-" + h, "sheet_key": "s", "department": d,
             "owner": o, "close_status": "未結案", "raw": {"Host": h, "負責人": o}}
            for h, d, o in [("h-mine", "資訊架構部", "王五"), ("h-other", "別的部門", "他人")]]
    r = client.post("/api/import", json={"findings": rows, "sheet_columns": {"s": ["Host", "負責人"]}})
    assert r.status_code == 200, r.text


def _login(client, who):
    assert client.post("/api/login", json={"username": who, "password": "pw12345"}).status_code == 200


def test_every_api_route_rejects_anonymous(client, engine, monkeypatch):
    """路由表自動盤點：之後新增的端點沒擋住，這支就會紅。"""
    _seed(client, engine)
    monkeypatch.setattr(config, "NO_AUTH", False)
    seen, leaked = 0, []
    for route in m.app.routes:
        if not isinstance(route, APIRoute) or not route.path.startswith("/api/") or route.path in PUBLIC:
            continue
        url = re.sub(r"\{[^}]+\}", "1", route.path)
        for method in sorted(route.methods):
            seen += 1
            r = client.request(method, url)
            if r.status_code != 401:
                leaked.append("%s %s -> %s" % (method, route.path, r.status_code))
    assert seen > 100 and not leaked, leaked


@pytest.mark.parametrize("url", READS)
def test_anonymous_401_then_login_200(client, engine, monkeypatch, url):
    _seed(client, engine)
    monkeypatch.setattr(config, "NO_AUTH", False)
    r = client.get(url)
    assert r.status_code == 401 and r.json() == {"detail": "請先登入"}, r.text[:200]
    _login(client, "boss")
    assert client.get(url).status_code == 200


def _export_cells(client):
    import io

    from openpyxl import load_workbook
    r = client.get("/api/export")
    assert r.status_code == 200, r.text[:200]
    wb = load_workbook(io.BytesIO(r.content), read_only=True)
    return {str(v) for ws in wb.worksheets for row in ws.iter_rows(values_only=True) for v in row}


@pytest.mark.parametrize("who", ["wang", "lead"])
def test_logged_in_scope_same_on_list_export_stats(client, engine, monkeypatch, who):
    """R11：清單、匯出、統計範圍一致（一般使用者看名下、部門窗口看自己部門，都只有 h-mine）。"""
    _seed(client, engine)
    monkeypatch.setattr(config, "NO_AUTH", False)
    _login(client, who)
    assert [f["host"] for f in client.get("/api/findings").json()] == ["h-mine"]
    if who == "wang":
        assert client.get("/api/export").status_code == 403   # 一般使用者本來就不能整份匯出（W23）
    else:
        cells = _export_cells(client)
        assert "h-mine" in cells and "h-other" not in cells
    removed = ("/api/cases", "/api/summary", "/api/report") if who == "wang" else ()   # W80：一般使用者拿掉的功能
    for url in removed:
        assert client.get(url).status_code == 403, url
    for url in ("/api/snapshot?full=1", "/api/cases", "/api/summary", "/api/report", "/api/owners"):
        if url in removed:
            continue
        body = client.get(url)
        assert body.status_code == 200 and "h-other" not in body.text and "他人" not in body.text, url
    if not removed:
        assert client.get("/api/summary").json() and client.get("/api/reconcile").status_code == 200
    client.post("/api/logout")
    assert client.get("/api/findings").status_code == 401


# API 說明頁：不在 /api/ 底下，開登入時一律 404（含已登入的人）
DOCS = ["/docs", "/docs/oauth2-redirect", "/redoc", "/openapi.json"]
NON_API_PAGES = {""}   # 掛在根目錄的前端靜態檔


@pytest.mark.parametrize("mode", ["login", "ad", "production"])
def test_api_docs_closed_when_login_required(client, engine, monkeypatch, mode):
    _seed(client, engine)
    monkeypatch.setattr(config, "NO_AUTH", mode != "login")
    if mode == "ad":   # AD 登入是在設定畫面開的，啟動後才生效
        with sessionmaker(bind=engine, class_=Session)() as s:
            appsettings.set_ad_config(s, {"enabled": True, "servers": ["10.30.0.1"], "base_dn": "DC=x"})
    if mode == "production":
        monkeypatch.setattr(config, "PRODUCTION", True)
    assert [(u, client.get(u).status_code) for u in DOCS] == [(u, 404) for u in DOCS]
    if mode != "ad":
        _login(client, "boss")
        assert [(u, client.get(u).status_code) for u in DOCS] == [(u, 404) for u in DOCS]


def test_every_non_api_route_is_listed(client):
    """路由表盤點：/api/ 以外只有首頁、靜態檔與說明頁；多出新路由這支就會紅。"""
    paths = {r.path for r in m.app.routes if not r.path.startswith("/api/")}
    assert paths <= set(DOCS) | NON_API_PAGES, paths - set(DOCS) - NON_API_PAGES


@pytest.mark.parametrize("flag", ["NO_AUTH", "FORCE_OPEN"])
def test_open_modes_anonymous_unchanged(client, engine, monkeypatch, flag):
    _seed(client, engine)
    monkeypatch.setattr(config, "NO_AUTH", False)
    monkeypatch.setattr(config, flag, True)
    for url in READS + DOCS:
        assert client.get(url).status_code == 200, url
    assert len(client.get("/api/findings").json()) == 2   # 匿名仍是最高權限


# ── 前端：登入過期偵測（把 webext.js 的 <wxAuth> 段落拿出來用 node 跑）──
_JS = Path(__file__).resolve().parents[1] / "frontend" / "js" / "webext.js"


@pytest.mark.skipif(not shutil.which("node"), reason="沒有 node")
def test_frontend_expired_session_detection():
    src = _JS.read_text(encoding="utf-8")
    found = re.search(r"// <wxAuth>.*?// </wxAuth>", src, re.S)
    assert found, "webext.js 沒有登入過期處理"
    script = found.group(0) + r"""
(async function () {
  var out = {};
  async function run(name, url, status, me) {
    var expired = 0;
    var g = authGuard(function (u) {
      var meCall = u === '/api/me';
      return Promise.resolve({ ok: true, status: meCall ? 200 : status, json: function () { return Promise.resolve(me); } });
    }, function () { expired++; });
    await g.fetch(url); await g.fetch(url);
    out[name] = expired;
  }
  var gone = { authenticated: false, open_write: false };
  await run('expired', '/api/snapshot-meta', 401, gone);
  await run('badPassword', '/api/login', 401, gone);
  await run('stillLoggedIn', '/api/dept-query?q=ab', 401, { authenticated: true });
  await run('openMode', '/api/dept-query?q=ab', 401, { authenticated: false, open_write: true });
  await run('ok200', '/api/snapshot', 200, gone);
  console.log(JSON.stringify(out));
})();
"""
    r = subprocess.run(["node", "-"], input=script, capture_output=True, text=True, encoding="utf-8")
    assert r.returncode == 0, r.stderr
    assert json.loads(r.stdout) == {"expired": 1, "badPassword": 0, "stillLoggedIn": 0, "openMode": 0, "ok200": 0}


# ── W29-F2：用子路徑啟動（uvicorn --root-path／UVICORN_ROOT_PATH）時，登入檢查照樣生效 ──
SUBPATH_401 = ["/api/findings", "/api/snapshot", "/api/export"]


def _asgi_get(path, root_path):
    """照 uvicorn 0.49 的樣子組 scope：path 前面接著 root_path。TestClient(root_path=) 重現不了。"""
    import asyncio

    scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "GET", "scheme": "http",
             "path": root_path + path, "raw_path": (root_path + path).encode(), "root_path": root_path,
             "query_string": b"", "headers": [(b"host", b"t")], "client": ("127.0.0.1", 1), "server": ("t", 80)}
    sent = []

    async def run():
        first = [{"type": "http.request", "body": b"", "more_body": False}]

        async def receive():
            if first:
                return first.pop()
            await asyncio.Event().wait()

        async def send(msg):
            sent.append(msg)

        await m.app(scope, receive, send)

    asyncio.run(run())
    return next(x["status"] for x in sent if x["type"] == "http.response.start")


def test_subpath_scope_still_requires_login(client, engine, monkeypatch):
    _seed(client, engine)
    monkeypatch.setattr(config, "NO_AUTH", False)
    assert [(u, _asgi_get(u, "/wv")) for u in SUBPATH_401 + DOCS] == \
        [(u, 401) for u in SUBPATH_401] + [(u, 404) for u in DOCS]
    assert _asgi_get("/api/health", "/wv") == 200


def test_subpath_real_uvicorn_still_requires_login(client, engine, monkeypatch):
    import socket
    import threading
    import time
    import urllib.error
    import urllib.request

    import uvicorn

    _seed(client, engine)
    monkeypatch.setattr(config, "NO_AUTH", False)
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(m.app, root_path="/wv", lifespan="off", log_level="warning"))
    th = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
    th.start()
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def status(u):
        try:
            with opener.open("http://127.0.0.1:%d%s" % (port, u), timeout=20) as r:
                return r.status
        except urllib.error.HTTPError as e:
            return e.code

    try:
        for _ in range(200):
            if server.started:
                break
            time.sleep(0.05)
        assert server.started
        got = [(u, status(u)) for u in SUBPATH_401 + DOCS]
        assert got == [(u, 401) for u in SUBPATH_401] + [(u, 404) for u in DOCS]
    finally:
        server.should_exit = True
        th.join(10)
        sock.close()


def _break_ad_read(monkeypatch):
    def boom(_db):
        raise RuntimeError("讀不到設定")

    monkeypatch.setattr(appsettings, "get_ad_config", boom)


def _set_ad(engine, enabled):
    with sessionmaker(bind=engine, class_=Session)() as s:
        appsettings.set_ad_config(s, {"enabled": enabled, "servers": ["10.30.0.1"], "base_dn": "DC=x"})


def _statuses(client):
    return [client.get(u).status_code for u in ["/api/findings", "/api/snapshot"]]


# ── W29-F3：讀不到 AD 設定沿用上一次讀到的值；AD 列存壞要求登入 ──
def test_read_error_keeps_last_open_mode(client, engine, monkeypatch):
    """免登入機器讀過一次後，資料庫一時忙碌不能把人擋在外面。"""
    _seed(client, engine)
    _set_ad(engine, False)
    assert _statuses(client) == [200, 200]
    _break_ad_read(monkeypatch)
    assert _statuses(client) == [200, 200]


def test_read_error_keeps_last_login_required(client, engine, monkeypatch):
    _seed(client, engine)
    _set_ad(engine, True)
    assert _statuses(client) == [401, 401]
    _break_ad_read(monkeypatch)
    assert _statuses(client) == [401, 401]


@pytest.mark.parametrize("value", ["{bad", "", "null", "[]"])
def test_corrupt_ad_row_requires_login(client, engine, monkeypatch, caplog, value):
    _seed(client, engine)
    with sessionmaker(bind=engine, class_=Session)() as s:
        s.add(AppSetting(key="ad", value=value))
        s.commit()
    assert _statuses(client) == [401, 401]
    assert "AD 設定內容損壞" in caplog.text
    _break_ad_read(monkeypatch)   # 損壞也算讀到過：之後出錯不能變回免登入
    assert _statuses(client) == [401, 401]
    monkeypatch.undo()
    _login(client, "boss")   # 本地帳號仍能登入進去修設定
    assert _statuses(client) == [200, 200]


def test_missing_ad_row_stays_open(client, engine):
    _seed(client, engine)
    with sessionmaker(bind=engine, class_=Session)() as s:
        assert s.query(AppSetting).filter_by(key="ad").first() is None
    assert _statuses(client) == [200, 200]


def test_saving_ad_settings_drops_last_value(client, engine, monkeypatch):
    """剛在畫面開啟 AD 就讀不到設定：不能沿用開啟前的「免登入」。"""
    _seed(client, engine)
    assert _statuses(client) == [200, 200]
    r = client.post("/api/ad-settings", json={"enabled": True, "servers": ["10.30.0.1"], "base_dn": "DC=x"})
    assert r.status_code == 200, r.text
    _break_ad_read(monkeypatch)
    assert _statuses(client) == [401, 401]


def test_unreadable_ad_config_requires_login(client, engine, monkeypatch):
    """服務剛啟動（從沒讀到過）就讀不到 AD 設定：要求登入（fail closed）。"""
    _seed(client, engine)
    monkeypatch.setattr(m, "_last_open", None, raising=False)   # _seed 匯入時讀過了，清掉＝剛啟動
    _break_ad_read(monkeypatch)
    got = [(u, client.get(u).status_code) for u in ["/api/findings", "/api/snapshot", "/docs", "/openapi.json"]]
    assert got == [("/api/findings", 401), ("/api/snapshot", 401), ("/docs", 404), ("/openapi.json", 404)]


@pytest.mark.skipif(not shutil.which("node"), reason="沒有 node")
def test_frontend_api_link_click_keeps_open_behavior():
    src = _JS.read_text(encoding="utf-8")
    found = re.search(r"// <wxLink>.*?// </wxLink>", src, re.S)
    assert found, "webext.js 沒有 /api/ 連結點擊處理"
    script = found.group(0) + r"""
var out = {};
function run(name, target, mods) {
  var prevented = 0, checked = 0, downloaded = [];
  var a = { getAttribute: function (k) { return k === 'href' ? '/api/x' : (k === 'target' ? target : null); } };
  var e = Object.assign({ button: 0, target: { closest: function () { return a; } },
                          preventDefault: function () { prevented++; } }, mods);
  apiLinkClick(e, function () { checked++; }, function (u) { downloaded.push(u); });
  out[name] = [prevented, checked, downloaded.join()];
}
run('plain', null, {});
run('blank', '_blank', {});
run('ctrl', null, { ctrlKey: true });
run('meta', null, { metaKey: true });
run('shift', null, { shiftKey: true });
run('middle', null, { button: 1 });
console.log(JSON.stringify(out));
"""
    r = subprocess.run(["node", "-"], input=script, capture_output=True, text=True, encoding="utf-8")
    assert r.returncode == 0, r.stderr
    keep = [0, 1, ""]
    assert json.loads(r.stdout) == {"plain": [1, 0, "/api/x"], "blank": keep, "ctrl": keep, "meta": keep,
                                    "shift": keep, "middle": keep}
    assert re.search(r"addEventListener\('auxclick'", src), "中鍵走 auxclick，沒掛上"
