"""W79（U45）：一般帳號的總覽只能有本人名下。

總覽吃 /api/snapshot，伺服器有快取、瀏覽器也有快取；兩邊都不能把管理員看到的全部資料交給下一位一般帳號。
"""
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest
from sqlalchemy.orm import Session, sessionmaker

from webvuln import config, security

SHEET = "1-系統弱點"
COLS = ["Host", "Name", "部門", "負責人", "Solution"]
ME = "段譽"


def _seed(client, engine):
    fs = []
    for i, owner in enumerate([ME, ME, "喬峰", "虛竹", "虛竹"]):
        raw = {"Host": f"10.0.7.{i}", "Name": f"弱點{i}", "部門": "資訊架構部", "負責人": owner, "Solution": f"解法{i}"}
        fs.append(dict(sheet_key=SHEET, plugin_id=str(200 + i), name=f"弱點{i}", host=raw["Host"], severity="High",
                       department="資訊架構部", owner=owner, close_status="未結案", raw=raw))
    assert client.post("/api/import", json={"source_file": "t.xlsx", "findings": fs,
                                            "sheet_columns": {SHEET: COLS}}).status_code == 200
    ids = [x["id"] for x in sorted(client.get("/api/findings").json(), key=lambda r: r["name"])]
    with sessionmaker(bind=engine, expire_on_commit=False, class_=Session)() as s:
        security.create_user(s, "boss", "pw12345", role="super_admin", display_name="管理員")
        # AD 帶進來的顯示名常帶英文名；部門有設也不會因此看到整個部門
        security.create_user(s, "u1", "pw12345", role="user", display_name=ME + " Yu", department="資訊架構部")
    return ids


def _login(client, u):
    client.post("/api/logout")
    assert client.post("/api/login", json={"username": u, "password": "pw12345"}).status_code == 200


def _owners(client, full):
    r = client.get("/api/snapshot", params={"full": 1} if full else {})
    assert r.status_code == 200
    return sorted(row["負責人"] for sh in r.json()["sheets"] for row in sh["rows"])


@pytest.mark.parametrize("full", [False, True])
@pytest.mark.parametrize("order", [("boss", "u1", "boss"), ("u1", "boss", "u1")])
def test_snapshot_cache_never_crosses_users(client, engine, monkeypatch, order, full):
    _seed(client, engine)
    monkeypatch.setattr(config, "NO_AUTH", False)
    everyone = sorted([ME, ME, "喬峰", "虛竹", "虛竹"])
    for u in order:
        _login(client, u)
        assert _owners(client, full) == (everyone if u == "boss" else [ME, ME]), u
        assert _owners(client, full) == (everyone if u == "boss" else [ME, ME]), u   # 第二次走快取


def test_raw_data_and_meta_follow_the_account(client, engine, monkeypatch):
    ids = _seed(client, engine)
    monkeypatch.setattr(config, "NO_AUTH", False)
    _login(client, "boss")
    boss_sig = client.get("/api/snapshot-meta").json()["scope_sig"]
    assert [client.get(f"/api/findings/{i}/raw").status_code for i in ids] == [200] * 5
    _login(client, "u1")
    assert client.get("/api/snapshot-meta").json()["scope_sig"] != boss_sig   # 瀏覽器快取鍵會不同
    assert [client.get(f"/api/findings/{i}/raw").status_code for i in ids] == [200, 200, 403, 403, 403]
    full = client.get("/api/snapshot", params={"full": 1}).text
    assert "解法0" in full and "解法1" in full
    assert not any(f"解法{i}" in full for i in (2, 3, 4))


# ── 前端：把 webext.js 裡實際的函式拿出來用 node 跑 ──
_JS = Path(__file__).resolve().parents[1] / "frontend" / "js" / "webext.js"


def _node(script):
    r = subprocess.run(["node", "-"], input=script, capture_output=True, text=True, encoding="utf-8")
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)


def _func(src, name, indent):
    m = re.search(r"(?ms)^%sasync function %s\(\) \{.*?^%s\}\n" % (indent, name, indent), src)
    assert m, name
    return m.group(0)


@pytest.mark.skipif(not shutil.which("node"), reason="沒有 node")
def test_frontend_login_clears_previous_user_and_reloads():
    src = _JS.read_text(encoding="utf-8")
    clear = re.search(r"(?ms)^  async function clearLocalData\(\) \{.*?^  \}\n", src)
    assert clear
    script = r"""
var log = [], store = { 'vulnDashboard.v2': 'x', 'vulnDashboard.dept': '舊部門', 'wx_dept': 'x' }, idb = { old: 1 };
var localStorage = { removeItem: function (k) { delete store[k]; }, setItem: function (k, v) { store[k] = v; } };
var _IDB_STORE = 'snap';
function idbOpen() { return Promise.resolve({ transaction: function () { var t = {
  objectStore: function () { return { clear: function () { idb = {}; setTimeout(function () { t.oncomplete(); }, 0); } }; } };
  return t; } }); }
var user = { value: 'u1' }, pass = { value: 'p' }, err = { style: {} };
function fetch() { return Promise.resolve({ ok: true }); }
function jget() { return Promise.resolve({ department: null }); }
var location = { reload: function () { log.push({ idb: Object.keys(idb).length, keys: Object.keys(store) }); } };
""" + clear.group(0) + _func(src, "doLogin", "    ") + r"""
doLogin().then(function () { console.log(JSON.stringify(log)); });
"""
    assert _node(script) == [{"idb": 0, "keys": []}]   # 清完才整頁重載，而且只重載一次


@pytest.mark.skipif(not shutil.which("node"), reason="沒有 node")
def test_frontend_snapshot_cache_key_carries_scope():
    src = _JS.read_text(encoding="utf-8")
    line = re.search(r"(?m)^\s*var key = \(meta && meta\.batch_id != null\).*$", src)
    assert line
    script = r"""
function k(meta) { """ + line.group(0) + r"""
  return key; }
var base = { batch_id: 1, imported_at: 't', ov_sig: 'o' };
console.log(JSON.stringify([k(Object.assign({ scope_sig: '' }, base)), k(Object.assign({ scope_sig: '|段譽||0' }, base))]));
"""
    a, b = _node(script)
    assert a != b and "段譽" in b
