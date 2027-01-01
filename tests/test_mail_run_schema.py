"""P18 工作單 A：mail_run 表、mail_log 三欄與唯一索引的升版（設計第 3 節；驗收 §6 第 15 項）。"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest
from sqlalchemy import create_engine, inspect
from sqlalchemy.exc import IntegrityError

from webvuln import db as dbmod

APP = Path(__file__).resolve().parents[1]
INDEX = "uq_mail_log_run_item"
NEW_COLS = {"run_id", "item_key", "attempted_at"}
RUN_COLS = {"id", "kind", "week", "lock_key", "request_id", "owner_token", "claim_raw", "heartbeat_at", "status",
            "error_kind", "parent_run_id", "root_run_id", "scope_dept", "scope_params", "trigger", "by_user",
            "test_mode", "created_at", "finished_at"}
# 升版前（P18 之前）的 mail_log：照舊模型寫死，模擬正式機現有的庫
OLD_MAIL_LOG = [
    "CREATE TABLE mail_log (id INTEGER NOT NULL PRIMARY KEY, sent_at DATETIME NOT NULL, sender VARCHAR(100), "
    "owner VARCHAR(100), \"to\" VARCHAR(300), cc VARCHAR(500), mode VARCHAR(20) NOT NULL, "
    "status VARCHAR(20) NOT NULL, count INTEGER NOT NULL, error TEXT)",
    "CREATE INDEX ix_mail_log_sent_at ON mail_log (sent_at)",
    "CREATE INDEX ix_mail_log_sender ON mail_log (sender)",
    "CREATE TABLE app_setting (id INTEGER NOT NULL PRIMARY KEY, \"key\" VARCHAR(100) NOT NULL UNIQUE, value TEXT)",
    "INSERT INTO mail_log (sent_at, sender, owner, \"to\", cc, mode, status, count) VALUES "
    "('2026-10-26 08:00:00.000000', 's', '喬峰', 'a@corp.test', '', 'send', 'ok', 2), "
    "('2026-10-26 08:00:01.000000', 's', '段譽', '', '', 'skip', 'skip', 1)",
    "INSERT INTO app_setting (\"key\", value) VALUES ('auto_mail_claim:2026-W44', '\"running|2026-10-26T08:00:00\"')",
]
OLD_ROWS_SQL = "SELECT id, sent_at, sender, owner, \"to\", cc, mode, status, count, error FROM mail_log ORDER BY id"


def _url(path):
    return "sqlite:///" + path.as_posix()


def _sql(url, *texts):
    eng = create_engine(url)
    try:
        with eng.begin() as conn:
            out = []
            for t in texts:
                r = conn.exec_driver_sql(t)
                out = [tuple(x) for x in r.fetchall()] if r.returns_rows else []
            return out
    finally:
        eng.dispose()


def _schema(url):
    eng = create_engine(url)
    try:
        insp = inspect(eng)
        tables = set(insp.get_table_names())
        cols = {t: [c["name"] for c in insp.get_columns(t)] for t in ("mail_log", "mail_run") if t in tables}
        idx = [i for i in insp.get_indexes("mail_log") if i["name"] == INDEX] if "mail_log" in tables else []
        return tables, cols, idx
    finally:
        eng.dispose()


def _assert_new(url):
    tables, cols, idx = _schema(url)
    assert "mail_run" in tables and set(cols["mail_run"]) == RUN_COLS
    for name in NEW_COLS:
        assert cols["mail_log"].count(name) == 1
    assert len(idx) == 1 and idx[0]["unique"] and idx[0]["column_names"] == ["run_id", "item_key"]


def _old_db(tmp_path, name="old.db"):
    url = _url(tmp_path / name)
    _sql(url, *OLD_MAIL_LOG)
    return url


def _boot(url):
    eng = dbmod._make_engine(url)
    try:
        dbmod.init_db(eng)
    finally:
        eng.dispose()


def test_fresh_db_has_new_schema(tmp_path):
    url = _url(tmp_path / "new.db")
    _boot(url)
    _assert_new(url)


def test_old_db_boot_twice_keeps_rows(tmp_path):
    url = _old_db(tmp_path)
    before = _sql(url, OLD_ROWS_SQL)
    claim = _sql(url, "SELECT value FROM app_setting")
    _boot(url)
    _boot(url)
    _assert_new(url)
    assert _sql(url, OLD_ROWS_SQL) == before and len(before) == 2
    assert _sql(url, "SELECT value FROM app_setting WHERE \"key\" LIKE 'auto_mail_claim:%'") == claim
    assert _sql(url, "SELECT run_id, item_key, attempted_at FROM mail_log") == [(None, None, None)] * 2


def test_unique_index_and_old_code_insert(tmp_path):
    url = _old_db(tmp_path)
    _boot(url)
    ins = ("INSERT INTO mail_log (sent_at, mode, status, count, run_id, item_key) VALUES "
           "('2026-10-27 08:00:00', 'send', 'pending', 1, 1, 'k')")
    _sql(url, ins)
    with pytest.raises(IntegrityError):
        _sql(url, ins)
    # 退版：舊程式不帶新欄，多筆空值不撞唯一索引
    old = "INSERT INTO mail_log (sent_at, mode, status, count) VALUES ('2026-10-27 08:00:00', 'send', 'ok', 1)"
    _sql(url, old, old)


def test_mail_run_unique_keys(tmp_path):
    url = _url(tmp_path / "u.db")
    _boot(url)

    def ins(request_id, lock):
        _sql(url, "INSERT INTO mail_run (kind, request_id, lock_key, status, root_run_id, test_mode, created_at, "
                  "heartbeat_at, \"trigger\") VALUES ('auto', '%s', %s, 'sending', 0, 0, '2026-10-27', '2026-10-27', "
                  "'schedule')" % (request_id, lock))

    ins("r1", "'auto'")
    with pytest.raises(IntegrityError):
        ins("r2", "'auto'")
    with pytest.raises(IntegrityError):
        ins("r1", "NULL")
    ins("r3", "NULL")
    ins("r4", "NULL")


# ── alembic（只用於開發與演練）──
def _alembic(url, *args):
    code = ("import os, sys; app = os.getcwd(); "
            "sys.path = [p for p in sys.path if os.path.abspath(p or '.') != app]; "
            "from alembic import command; from alembic.config import Config; c = Config(); "
            "c.set_main_option('script_location', os.path.join(app, 'alembic')); "
            "getattr(command, sys.argv[1])(c, sys.argv[2])")
    r = subprocess.run([sys.executable, "-c", code, *args], cwd=str(APP), env=dict(os.environ, WEBVULN_DB_URL=url),
                       capture_output=True, encoding="utf-8", errors="replace")
    assert r.returncode == 0, r.stderr


@pytest.fixture
def need_alembic():
    probe = subprocess.run([sys.executable, "-c", "import sys; sys.path.pop(0); import alembic.config"],
                           cwd=str(APP), capture_output=True)
    if probe.returncode:
        pytest.skip("這個 Python 沒裝 alembic")


def test_alembic_stamp_up_down_up_keeps_rows(tmp_path, need_alembic):
    url = _old_db(tmp_path)
    before = _sql(url, OLD_ROWS_SQL)
    # head 之後的版本（已送複掃 3ce860a8fb70）會對 case_overlay 加欄；真正的舊庫一定有這張表
    _sql(url, "CREATE TABLE case_overlay (id INTEGER NOT NULL PRIMARY KEY)")
    _sql(url, "CREATE TABLE finding (id INTEGER NOT NULL PRIMARY KEY)")   # W18（3f1706160ae8）對它加欄
    _alembic(url, "stamp", "e1f2a3b4c5d6")
    _alembic(url, "upgrade", "head")
    _assert_new(url)
    _alembic(url, "downgrade", "e1f2a3b4c5d6")
    tables, cols, idx = _schema(url)
    assert "mail_run" not in tables and not NEW_COLS & set(cols["mail_log"]) and not idx
    assert _sql(url, OLD_ROWS_SQL) == before
    _alembic(url, "upgrade", "head")
    _assert_new(url)
    assert _sql(url, OLD_ROWS_SQL) == before


def test_alembic_after_init_db_is_idempotent(tmp_path, need_alembic):
    """init_db 已補好表與欄的庫，再 stamp 舊版跑 upgrade 不得因「已存在」失敗。"""
    url = _old_db(tmp_path)
    _boot(url)
    _alembic(url, "stamp", "e1f2a3b4c5d6")
    _alembic(url, "upgrade", "head")
    _assert_new(url)


def test_alembic_empty_db_up_down_up(tmp_path, need_alembic):
    url = _url(tmp_path / "empty.db")
    _alembic(url, "upgrade", "head")
    assert "mail_run" in _schema(url)[0]
    _alembic(url, "downgrade", "base")
    assert "mail_run" not in _schema(url)[0]
    _alembic(url, "upgrade", "head")
    _boot(url)
    _assert_new(url)
