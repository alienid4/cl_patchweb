"""ops/check_mail_runs.py：唯讀、各項檢查抓得到、乾淨資料庫通過（P18 工作單 F）。"""
import datetime as dt
import hashlib
import importlib.util
import json
from pathlib import Path

import pytest

from webvuln.models import AppSetting, MailLog, MailRun

_spec = importlib.util.spec_from_file_location(
    "check_mail_runs", Path(__file__).resolve().parents[1] / "ops" / "check_mail_runs.py")
chk = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(chk)


def _run(s, rid, status, rows, lock=None, beat=None, kind="auto"):
    beat = beat or dt.datetime.now()
    s.add(MailRun(id=rid, kind=kind, status=status, lock_key=lock, request_id="r%d" % rid, heartbeat_at=beat,
                  created_at=beat))
    for i, st in enumerate(rows):
        s.add(MailLog(run_id=rid, item_key="k%d" % i, status=st, to="user%d@test.invalid" % i))


def _db(engine) -> Path:
    return Path(engine.url.database)


def _hashes(db: Path) -> list:
    """主檔與 WAL 內容的雜湊。唯讀開 WAL 庫時 SQLite 可能補一個空的 -wal，空檔與沒有檔同義。"""
    wal = db.with_name(db.name + "-wal")
    return [hashlib.sha256(db.read_bytes()).hexdigest(),
            hashlib.sha256(wal.read_bytes() if wal.exists() else b"").hexdigest()]


def test_clean_db_passes_and_file_is_untouched(engine, session, capsys):
    _run(session, 1, "done", ["ok", "partial", "failed", "skip", "confirmed"])
    _run(session, 2, "aborted", ["sending", "pending"])          # 預期殘留，不算錯
    _run(session, 3, "sending", ["ok", "sending", "pending"], lock="auto")
    session.add(AppSetting(key="auto_mail_state", value=json.dumps(
        {"history": [{"run_id": 1, "sent": 2, "failed": 1, "partial": 1, "skipped": 1, "pending": 0, "uncertain": 0}]})))
    session.commit()
    session.close()
    engine.dispose()
    before = _hashes(_db(engine))
    assert chk.main(["--db", str(_db(engine))]) == 0
    assert _hashes(_db(engine)) == before
    out = capsys.readouterr().out
    assert "比對過執行紀錄 1 輪" in out and "test.invalid" not in out


@pytest.mark.parametrize("status,rows,lock,age,expect", [
    ("done", ["ok", "pending"], None, 0, "未結清"),
    ("done", ["uncertain"], None, 0, "未結清"),
    ("done", ["sending"], None, 0, "未結清"),
    ("interrupted", ["ok"], "auto", 0, "lock_key"),
    ("sending", ["pending"], "auto", 31, "停滯超過 30 分"),
    ("done", ["ok", "weird"], None, 0, "認不得"),
])
def test_problem_is_reported(engine, session, capsys, status, rows, lock, age, expect):
    _run(session, 1, status, rows, lock=lock, beat=dt.datetime.now() - dt.timedelta(minutes=age))
    session.commit()
    before = _hashes(_db(engine))
    assert chk.main(["--db", str(_db(engine))]) == 1
    assert expect in capsys.readouterr().out
    assert _hashes(_db(engine)) == before


def test_record_total_and_orphan_rows(engine, session, capsys):
    _run(session, 1, "done", ["ok", "ok"])
    session.add(MailLog(run_id=99, item_key="x", status="ok"))
    session.add(AppSetting(key="auto_mail_state", value=json.dumps(
        {"last_run": {"run_id": 1, "sent": 1, "failed": 0, "skipped": 0, "pending": 0, "uncertain": 0}})))
    session.commit()
    assert chk.main(["--db", str(_db(engine))]) == 1
    out = capsys.readouterr().out
    assert "執行紀錄的筆數加總 1，逐封紀錄 2 列" in out and "不存在的輪 99" in out


def test_smtp_log_must_cover_ok_rows(engine, session, tmp_path, capsys):
    _run(session, 1, "done", ["ok", "ok"])
    session.commit()
    log = tmp_path / "smtp.jsonl"
    log.write_text(json.dumps({"rcpts": ["user0@test.invalid"]}) + "\n", encoding="utf-8")
    assert chk.main(["--db", str(_db(engine)), "--smtp-log", str(log)]) == 1
    assert "找不到" in capsys.readouterr().out
    with log.open("a", encoding="utf-8") as f:
        f.write(json.dumps({"rcpts": ["user1@test.invalid"]}) + "\n")
    assert chk.main(["--db", str(_db(engine)), "--smtp-log", str(log)]) == 0


def test_missing_db_is_not_created(tmp_path):
    db = tmp_path / "nope.db"
    assert chk.main(["--db", str(db)]) == 2
    assert not db.exists()
