"""W23-6：匯出／列印留紀錄；正式機不准免登入。"""
import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from webvuln import config, main
from webvuln.models import AuditLog


def test_export_and_print_logged_and_log_is_append_only(client, engine):
    row = dict(sheet_key="1-s", plugin_id="p1", name="n", host="10.1.1.1", severity="High", owner="王一",
               department="甲部", close_status="未結案")
    client.post("/api/import", json={"source_file": "t.xlsx", "findings": [row]})
    assert client.get("/api/export").status_code == 200
    fid = client.get("/api/findings").json()[0]["id"]
    assert client.post("/api/export/rows", json={"ids": [fid]}).status_code == 200
    assert client.post("/api/export/log", json={"kind": "print", "condition": "週報", "count": 3}).status_code == 200
    assert client.post("/api/export/log", json={"kind": "zzz"}).status_code == 400
    with Session(engine) as s:
        got = [a.detail for a in s.execute(select(AuditLog).where(AuditLog.action == "export")
                                           .order_by(AuditLog.id)).scalars()]
    assert [d.split()[:2] for d in got] == [["xlsx", "count=1"], ["xlsx-rows", "count=1"], ["print", "count=3"]]


def test_production_refuses_open_mode(client, engine, monkeypatch):
    monkeypatch.setattr(config, "PRODUCTION", True)
    monkeypatch.setattr(config, "NO_AUTH", True)
    monkeypatch.setattr(main, "SessionLocal", lambda: Session(engine))
    with pytest.raises(RuntimeError, match="免登入"):
        main._refuse_open_production()
    assert client.get("/api/findings").status_code == 401          # 執行中也不放行
    monkeypatch.setattr(config, "FORCE_OPEN", True)
    assert client.get("/api/findings").status_code == 401
    monkeypatch.setattr(config, "NO_AUTH", False)
    monkeypatch.setattr(config, "FORCE_OPEN", False)
    main._refuse_open_production()
