"""總覽（快照）要跟週報同一套數字：系統上改過的負責人／部門要寫回快照列（2026-10-06：同部門差 6 筆）。"""
import pytest

from webvuln import query
from conftest import seed_owners


def _import(client):
    fs = []
    for i in range(3):
        fs.append(dict(sheet_key="s1", plugin_id=str(100 + i), name=f"弱點{i}", host=f"10.30.5.{i}",
                       severity="High", department="資訊架構部", owner="段譽", remediation_due="2026-07-19",
                       close_status="未結案",
                       raw={"Plugin ID": str(100 + i), "Host": f"10.30.5.{i}", "負責單位": "資訊架構部", "負責人": "段譽"}))
    fs.append(dict(sheet_key="s8", plugin_id="900", name="規則", host="h8", severity="High",
                   department="資訊架構部", owner="林甲", close_status="未結案",
                   raw={"Plugin ID": "900", "負責單位": "資訊架構部-林甲"}))
    assert client.post("/api/import", json={"source_file": "t.xlsx", "findings": fs}).status_code == 200
    return {r["host"]: r["id"] for r in client.get("/api/findings", params={"status": "全部"}).json()}


def _rows(client, sheet):
    snap = client.get("/api/snapshot", params={"full": 1}).json()
    return next(s for s in snap["sheets"] if s["name"] == sheet)["rows"]


@pytest.fixture(autouse=True)
def _owners_in_directory(engine):
    seed_owners(engine, "孫大文", "錢小芳")


@pytest.mark.usefixtures("legacy_cross_dept")
def test_override_reflected_in_snapshot(client):
    ids = _import(client)
    assert [r["負責單位"] for r in _rows(client, "s1")] == ["資訊架構部"] * 3
    r = client.post(f"/api/findings/{ids['10.30.5.1']}/overlay",
                    json={"set_owner": True, "owner": "孫大文", "set_department": True, "department": "網路部"})
    assert r.status_code == 200, r.text
    rows = _rows(client, "s1")   # 快取要跟著失效
    assert [(x["負責單位"], x["負責人"]) for x in rows] == [
        ("資訊架構部", "段譽"), ("網路部", "孫大文"), ("資訊架構部", "段譽")]


def test_override_on_combined_unit_owner_cell(client):
    ids = _import(client)
    client.post(f"/api/findings/{ids['h8']}/overlay", json={"set_owner": True, "owner": "錢小芳"})
    assert _rows(client, "s8")[0]["負責單位"] == "資訊架構部-錢小芳"


def test_report_buckets_exclusive(client):
    import datetime as dt
    t = dt.date.today()
    d = lambda n: (t + dt.timedelta(days=n)).isoformat()
    fs = [dict(sheet_key="s1", plugin_id=str(i), name=f"v{i}", host=f"h{i}", severity=sev, department="A",
               owner="x", remediation_due=due, close_status="未結案")
          for i, (sev, due) in enumerate([("Critical", d(-5)), ("High", d(10)), ("High", d(200)),
                                          ("Critical", None), ("Medium", d(-1)), ("Medium", d(5))])]
    assert client.post("/api/import", json={"source_file": "t.xlsx", "findings": fs}).status_code == 200
    rep = client.get("/api/report").json()
    assert (rep["overdue"], rep["soon"], rep["high_risk_only"], rep["high_risk"]) == (2, 2, 2, 4)
    assert sorted(r["host"] for r in client.get("/api/findings", params={"risk": "high_only"}).json()) == ["h2", "h3"]
    df = rep["due_fine"]   # 細分到期桶互斥、相加＝未結
    assert sum(df.values()) == rep["unresolved"] == 6
    assert (df["overdue"], df["d14"], df["d360"], df["no_due"]) == (2, 2, 1, 1)   # 200 天落在 181–360


def test_horizon_param(client):
    """拉霸＝時間推進 N 天；例外到期後就算應申請未申請（2026-10-07 使用者更正）。"""
    import datetime as dt
    t = dt.date.today()
    d = lambda n: (t + dt.timedelta(days=n)).isoformat()
    fs = [dict(sheet_key="s1", plugin_id=str(i), name=f"v{i}", host=f"h{i}", severity="High", department="A",
               owner="x", remediation_due=due, close_status="未結案") for i, due in enumerate([d(-5), d(20), d(100), d(400)])]
    fs.append(dict(sheet_key="s1", plugin_id="9", name="v9", host="hx", severity="High", department="A", owner="x",
                   remediation_due=d(-200), exception_due=d(85), remark="例外管理(iForm_1)", close_status="未結案"))
    assert client.post("/api/import", json={"source_file": "t.xlsx", "findings": fs}).status_code == 200
    hosts = lambda p: sorted(r["host"] for r in client.get("/api/findings", params=p).json())
    assert hosts({"should_apply": "true", "horizon": 0}) == ["h0", "h1"]            # 今天＝原規則（到期前 30 天）
    assert hosts({"should_apply": "true"}) == ["h0", "h1"]
    assert hosts({"applied": "true", "horizon": 0}) == ["hx"]
    assert hosts({"should_apply": "true", "horizon": 90}) == ["h0", "h1", "h2", "hx"]  # 第 90 天：例外(85 天)已到期
    assert hosts({"applied": "true", "horizon": 90}) == []
    assert hosts({"not_apply": "true", "horizon": 90}) == ["h3"]


def test_trend_and_change_follow_sheet_scope(client):
    """趨勢線／本期變化要跟著選的工作表（2026-10-27 公司機：卡片逾期 54、趨勢線 55）。"""
    fs = [dict(sheet_key=sk, plugin_id=str(i), name="v", host=f"h{i}", severity="High", department="A", owner="x",
               remediation_due="2026-01-01", close_status="未結案") for i, sk in enumerate(["s1", "s1", "s2"])]
    assert client.post("/api/import", json={"source_file": "t.xlsx", "findings": fs}).status_code == 200
    tr = client.get("/api/trend", params={"department": "A", "sheet": "s1"}).json()
    rep = client.get("/api/report", params={"department": "A", "sheet": "s1"}).json()
    assert (tr[-1]["open"], tr[-1]["overdue"]) == (rep["unresolved"], rep["overdue"]) == (2, 2)
    assert client.get("/api/trend", params={"department": "A"}).json()[-1]["open"] == 3
