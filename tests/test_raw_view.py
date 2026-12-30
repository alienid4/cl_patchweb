"""查詢分頁點一列看原始資料（W21）：本人／部門窗口／管理員看全部、其他 403（同部門遮罩等 W23）。"""
import pytest
from sqlalchemy.orm import Session, sessionmaker

from webvuln import config, security

SHEET = "1-系統弱點"
COLS = ["Host", "Port", "Name", "嚴重度", "部門", "負責人", "Description", "Plugin Output",
        "Solution", "See Also", "備註", "稽核自訂欄"]
SECRET_COLS = ["Description", "Plugin Output", "Solution", "See Also", "備註", "稽核自訂欄"]


def _row(i, owner, dept, port, host="10.30.169.114"):
    raw = {"Host": host, "Port": port, "Name": f"弱點{i}", "嚴重度": "High", "部門": dept, "負責人": owner,
           "Description": f"描述{i}", "Plugin Output": f"輸出{i}", "Solution": f"解法{i}",
           "See Also": f"參考{i}", "備註": f"備註{i}", "稽核自訂欄": f"自訂{i}"}
    return dict(sheet_key=SHEET, plugin_id=str(100 + i), name=f"弱點{i}", host=host, severity="High",
                department=dept, owner=owner, close_status="未結案", raw=raw)


@pytest.fixture
def data(client, engine, monkeypatch):
    fs = [_row(0, "段譽", "資訊架構部", "22"), _row(1, "喬峰", "資訊架構部", "443"),
          _row(2, "虛竹", "網路部", "80")]
    r = client.post("/api/import", json={"source_file": "t.xlsx", "findings": fs,
                                         "sheet_columns": {SHEET: COLS}})
    assert r.status_code == 200
    fac = sessionmaker(bind=engine, expire_on_commit=False, class_=Session)
    with fac() as s:
        security.create_user(s, "u1", "pw12345", role="user", display_name="段譽", department="資訊架構部")
        security.create_user(s, "d1", "pw12345", role="dept_admin", display_name="窗口", department="資訊架構部")
        security.create_user(s, "s1", "pw12345", role="super_admin", display_name="管理員")
    ids = {x["name"]: x["id"] for x in client.get("/api/findings").json()}
    monkeypatch.setattr(config, "NO_AUTH", False)
    return ids


def _login(client, u):
    client.post("/api/logout")
    assert client.post("/api/login", json={"username": u, "password": "pw12345"}).status_code == 200


def _get(client, fid):
    return client.get(f"/api/findings/{fid}/raw")


def test_own_row_all_fields(client, data):
    _login(client, "u1")
    j = _get(client, data["弱點0"]).json()
    assert [k for k, _ in j["fields"]] == COLS
    assert dict(j["fields"])["Plugin Output"] == "輸出0"
    assert j["masked"] == []


def test_same_dept_other_owner_masked(client, data):
    """W23 上線前：同部門別人名下一律 403。遮罩函式先保留（W23 接），這裡順便守住它的結果。"""
    _login(client, "u1")
    r = _get(client, data["弱點1"])
    assert r.status_code == 403
    for leak in ("描述1", "輸出1", "解法1", "參考1", "備註1", "自訂1", "10.30.169.114"):
        assert leak not in r.text


def test_peer_mask_kept_for_w23():
    from webvuln import main as m
    assert m._raw_peer_cols(COLS) == [c for c in COLS if c not in SECRET_COLS]


def test_no_permission_403(client, data):
    _login(client, "u1")
    assert _get(client, data["弱點2"]).status_code == 403
    _login(client, "d1")
    assert _get(client, data["弱點2"]).status_code == 403


def test_dept_admin_and_super_full(client, data):
    _login(client, "d1")
    assert _get(client, data["弱點1"]).json()["masked"] == []
    _login(client, "s1")
    assert dict(_get(client, data["弱點2"]).json()["fields"])["Solution"] == "解法2"


def test_not_logged_in_401(client, data):
    client.post("/api/logout")
    assert _get(client, data["弱點0"]).status_code == 401


def test_same_ip_returns_clicked_row(client, data):
    _login(client, "s1")
    for name, port in (("弱點0", "22"), ("弱點1", "443"), ("弱點2", "80")):
        j = _get(client, data[name]).json()
        assert j["name"] == name and dict(j["fields"])["Port"] == port


def test_old_batch_409(client, data):
    _login(client, "s1")
    old = data["弱點0"]
    assert client.post("/api/import", json={"source_file": "n.xlsx", "findings": [_row(9, "段譽", "資訊架構部", "1")]}).status_code == 200
    assert _get(client, old).status_code == 409
    assert _get(client, 999999).status_code == 404


def test_snapshot_ids_follow_rows(client):
    """快照每列帶自己的 finding id（含「中*2」展開列收回後），前端才能開到點的那一列。"""
    counted = _row(5, "段譽", "資訊架構部", "8080")
    counted["raw"]["嚴重度"] = "中*2"
    fs = [_row(0, "段譽", "資訊架構部", "22"), counted, dict(counted), _row(1, "喬峰", "資訊架構部", "443")]
    assert client.post("/api/import", json={"source_file": "t.xlsx", "findings": fs,
                                            "sheet_columns": {SHEET: COLS}}).status_code == 200
    for url in ("/api/snapshot", "/api/snapshot?full=1"):
        sh = client.get(url).json()["sheets"][0]
        assert len(sh["ids"]) == len(sh["rows"]) == 3
        for fid, row in zip(sh["ids"], sh["rows"]):
            assert dict(_get(client, fid).json()["fields"])["Port"] == row["Port"]
        assert all("__fid" not in r for r in sh["rows"])
