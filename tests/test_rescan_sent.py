"""W15 結案申請中「已送 N」：負責人勾「已送複掃」的筆數。只在進度＝結案申請中(等複掃)那一段有效。"""
import datetime as dt
import json
import shutil
import subprocess
from pathlib import Path

import pytest

from sqlalchemy import create_engine, inspect, select

from webvuln import casebackup, rowkey
from webvuln.db import _make_engine, init_db
from webvuln.models import AuditLog, Base, Case
from tests.test_submitted import _batch1, _f, _imp, _ids, _mark, d

H = "10.40.0.1"


def _send(client, fid, val=True, prog="等複掃"):
    return client.post(f"/api/findings/{fid}/overlay",
                       json={"set_progress": True, "progress": prog, "rescan_sent": val})


def _row(client, host=H):
    return next(r for r in client.get("/api/findings", params={"status": "全部"}).json() if r["host"] == host)


def _setup(client):
    _imp(client, _batch1(), "a.xlsx")
    return _ids(client)


def test_checked_counts_unchecked_does_not(client):
    ids = _setup(client)
    assert _send(client, ids[H]).status_code == 200
    _mark(client, ids["10.40.0.2"], "等複掃")            # 結案申請中但沒勾
    assert _row(client)["rescan_sent"] is True
    assert _row(client, "10.40.0.2")["rescan_sent"] is False
    pg = client.get("/api/report").json()["progress"]
    assert (pg["rescan"], pg["rescan_sent"]) == (2, 1)
    o = client.get("/api/owner-summary").json()[0]
    assert (o["rescan"], o["rescan_sent"]) == (2, 1)


def test_uncheck(client):
    ids = _setup(client)
    _send(client, ids[H])
    assert _send(client, ids[H], False).status_code == 200
    assert _row(client)["rescan_sent"] is False


def test_only_when_rescan(client, session):
    ids = _setup(client)
    r = _send(client, ids[H], True, "處理中")
    assert r.status_code == 400
    assert session.execute(select(Case).where(Case.host == H)).scalars().one().status != "處理中"   # 整筆沒寫


def test_leaving_rescan_invalidates(client):
    ids = _setup(client)
    _send(client, ids[H])
    _mark(client, ids[H], "處理中")
    assert _row(client)["rescan_sent"] is False
    _mark(client, ids[H], "等複掃")                       # 第二輪要重勾
    assert _row(client)["rescan_sent"] is False


def test_resave_keeps_check_and_logs_only_changes(client, session):
    ids = _setup(client)
    _send(client, ids[H])
    _mark(client, ids[H], "等複掃", set_note=True, note="只改備註")     # 沒帶 rescan_sent＝不動
    assert _row(client)["rescan_sent"] is True
    _send(client, ids[H])
    logs = [a.detail for a in session.execute(select(AuditLog).where(AuditLog.action == "set_overlay")).scalars()]
    assert sum("rescan_sent" in x for x in logs) == 1


def test_batch_undo_brings_check_back(client):
    ids = _setup(client)
    _send(client, ids[H])
    r = client.post("/api/findings/bulk-overlay",
                    json={"ids": [ids[H]], "set_progress": True, "progress": "處理中"}).json()
    assert _row(client)["rescan_sent"] is False
    assert client.post(f"/api/batch-edits/{r['batch_no']}/undo").status_code == 200
    assert _row(client)["rescan_sent"] is True


def test_backup_restore_carries_check(client, session):
    ids = _setup(client)
    _send(client, ids[H])
    data = casebackup.export(session)
    session.rollback()
    _mark(client, ids[H], "")
    casebackup.restore(session, data, overwrite=True, apply=True)
    assert _row(client)["rescan_sent"] is True


def test_old_backup_without_field_keeps_check(client, session):
    ids = _setup(client)
    _send(client, ids[H])
    data = casebackup.export(session)
    session.rollback()
    for it in data["items"]:
        it.pop("rescan_sent_at", None)
    rep = casebackup.restore(session, data, overwrite=True, apply=True)
    assert rep["conflict"] == 0
    assert _row(client)["rescan_sent"] is True


def test_init_db_adds_column_and_keeps_old_data(tmp_path):
    eng = _make_engine("sqlite:///" + (tmp_path / "old.db").as_posix())
    Base.metadata.create_all(eng)
    with eng.begin() as c:
        c.exec_driver_sql("ALTER TABLE case_overlay DROP COLUMN rescan_sent_at")
        c.exec_driver_sql("INSERT INTO case_overlay(vuln_key,status,is_orphan,source_closed,track_note,created_at,"
                          "updated_at,status_changed_at) VALUES('k','等複掃',0,0,'舊備註',"
                          "'2026-12-01','2026-12-01','2026-12-01')")
    init_db(eng)
    assert "rescan_sent_at" in {x["name"] for x in inspect(eng).get_columns("case_overlay")}
    with eng.connect() as c:
        assert tuple(c.exec_driver_sql("SELECT status,track_note,rescan_sent_at FROM case_overlay").one()) == (
            "等複掃", "舊備註", None)
    eng.dispose()


# ── 「已送 N」下鑽：筆數＝N（審查 M2）──
_DRILL_JS = r"""
const fs = require('fs');
const src = fs.readFileSync(process.argv[2], 'utf8');
const def = src.match(/^ *rescansent: \{.*test: (function \(r\) \{.*?\}) \},/m);
const drill = src.match(/^ *rescan_sent: (\{ progress: '等複掃', _stat: 'rescansent' \}),/m);
if (!def || !drill) { process.stdout.write('null'); process.exit(0); }
const test = eval('(' + def[1] + ')');
process.stdout.write(String(JSON.parse(fs.readFileSync(0, 'utf8')).filter(test).length));
"""


def test_drill_rows_equal_sent_number(client, tmp_path):
    node = shutil.which("node")
    if not node:
        pytest.skip("沒有 node，略過前端原檔測試")
    ids = _setup(client)
    _send(client, ids[H])
    _send(client, ids["10.40.0.2"])
    _mark(client, ids["10.40.0.5"], "等複掃")            # 結案申請中但沒勾
    n = client.get("/api/owner-summary").json()[0]["rescan_sent"]
    rows = client.get("/api/findings", params={"status": "未結案", "progress": "等複掃"}).json()
    assert (n, len(rows)) == (2, 3)
    h = tmp_path / "drill.js"
    h.write_text(_DRILL_JS, encoding="utf-8")
    js = Path(__file__).resolve().parents[1] / "frontend" / "js" / "webext.js"
    p = subprocess.run([node, str(h), str(js)], input=json.dumps(rows).encode("utf-8"), capture_output=True, timeout=60)
    assert p.returncode == 0, p.stderr.decode("utf-8", "replace")
    assert json.loads(p.stdout) == n, "前端沒有「已送」下鑽定義，或篩出的筆數不等於 N"
